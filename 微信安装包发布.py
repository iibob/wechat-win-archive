import base64
import datetime
import hashlib
import json
import sys
import time
from pathlib import Path

import requests


RELEASES_URL = 'https://api.github.com/repos/iibob/wechat-win-archive/releases'
TIMEOUT = (15, 60)
MAX_UPLOAD_ATTEMPTS = 3


def find_release(session, tag):
    # 按标签获取单个 Release 的接口只查已发布版本，草稿需要从列表中查找。
    url = f'{RELEASES_URL}?per_page=100'
    while url:
        response = session.get(url, timeout=TIMEOUT)
        response.raise_for_status()
        for release in response.json():
            if release['tag_name'] == tag:
                return release
        url = response.links.get('next', {}).get('url')
    return None


def verify_draft(release, tag, title, sha256):
    if (release['draft'] is not True or release['tag_name'] != tag
            or release['name'] != title or release['prerelease']
            or f'SHA256：{sha256}' not in (release['body'] or '').splitlines()):
        raise RuntimeError(f'{tag} 草稿信息与本地不符，请检查后再运行')


def verify_asset(asset, name, size, sha256):
    if (asset.get('name') != name or asset.get('state') != 'uploaded'
            or asset.get('size') != size or asset.get('digest') != f'sha256:{sha256}'):
        raise RuntimeError(f'{name} 的文件名、上传状态、大小或 SHA256 校验失败，请检查 GitHub 附件')


def upload_installer(session, release, path, name, sha256):
    tag, title = release['tag_name'], release['name']
    upload_url = release['upload_url'].split('{', 1)[0]
    for attempt in range(1, MAX_UPLOAD_ATTEMPTS + 1):
        asset = next((a for a in release['assets'] if a['name'] == name), None)
        if asset:
            # GitHub 在上传中断后可能留下同名空占位符。绝不覆盖已有文件。
            if asset['state'] != 'starter' or asset['size'] != 0:
                return asset
            response = session.delete(asset['url'], timeout=TIMEOUT)
            response.raise_for_status()

        print(f'正在上传 {name}（第 {attempt} 次）...')
        try:
            with path.open('rb') as file:
                response = session.post(
                    upload_url, params={'name': name}, data=file,
                    headers={'Content-Type': 'application/octet-stream'},
                    timeout=(30, 600)
                )
            response.raise_for_status()
            if response.status_code != 201:
                raise RuntimeError(f'上传返回意外状态码 {response.status_code}')
            return response.json()
        except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as error:
            if attempt == MAX_UPLOAD_ATTEMPTS:
                raise
            if error.response is not None and error.response.status_code not in (500, 502, 503, 504):
                raise
            print(f'上传请求失败，稍后重新检查草稿：{error}')
            time.sleep(2 ** attempt)
            # 响应超时也可能已经上传成功，先重新读取附件再决定是否重传。
            response = session.get(release['url'], timeout=TIMEOUT)
            response.raise_for_status()
            release = response.json()
            verify_draft(release, tag, title, sha256)


def create_release_and_upload_file(file_path, version, release_title, sha256, token):
    """先上传并校验安装包，最后才将草稿公开。"""
    path = Path(file_path)
    size = path.stat().st_size
    sha256 = sha256.lower()
    digest = hashlib.sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    if not size or digest.hexdigest() != sha256:
        raise ValueError(f'{path} 为空或 SHA256 与 version.json 不符')

    tag = f'v{version}'
    name = f'WeChatWin_{version}.exe'
    created = datetime.datetime.fromtimestamp(path.stat().st_ctime)
    body = f'版本：{tag}\n下载时间：{created:%Y-%m-%d %H:%M:%S}\nSHA256：{sha256}'

    with requests.Session() as session:
        session.headers.update({'Authorization': f'Bearer {token}'})
        release = find_release(session, tag)
        if release is None:
            response = session.post(RELEASES_URL, json={
                'tag_name': tag, 'name': release_title, 'body': body,
                'draft': True, 'prerelease': False
            }, timeout=TIMEOUT)
            response.raise_for_status()
            release = response.json()
        if release['draft'] is not True:
            if any(a['name'] == name and a['state'] == 'uploaded' and a['size'] > 0
                   for a in release['assets']):
                print(f'{tag} 已发布且已有 {name}，跳过')
                return
            raise RuntimeError(f'{tag} 已公开但缺少完整的 {name}，请检查该版本并手动补传')
        verify_draft(release, tag, release_title, sha256)
        asset = upload_installer(session, release, path, name, sha256)
        verify_asset(asset, name, size, sha256)

        # 上传可能耗时较长。公开前再次确认草稿中仍有刚刚校验的附件。
        response = session.get(release['url'], timeout=TIMEOUT)
        response.raise_for_status()
        draft = response.json()
        verify_draft(draft, tag, release_title, sha256)
        current = next((a for a in draft['assets'] if a['id'] == asset['id']), {})
        verify_asset(current, name, size, sha256)
        response = session.patch(release['url'], json={'draft': False}, timeout=TIMEOUT)
        response.raise_for_status()
        if response.json()['draft'] is not False:
            raise RuntimeError(f'{tag} 仍为草稿，请重新运行')
        print(f'{tag} 已发布，安装包 {name} 校验通过')


def main():
    directory = Path(r'E:\WeChat')
    token_path = directory / 'token.txt'
    with (directory / 'version.json').open(encoding='utf-8') as file:
        versions = json.load(file)
    if not isinstance(versions, dict) or not versions:
        raise ValueError('version.json 中没有版本记录')
    title, sha256 = list(versions.items())[-1]
    prefix, _, version = title.partition('_')
    if prefix != 'WeChatWin' or not version or not isinstance(sha256, str):
        raise ValueError('version.json 最后一条记录格式错误')
    encoded = token_path.read_text(encoding='utf-8').strip()
    token = base64.b64decode(encoded).decode('utf-8').strip()
    if not token:
        raise ValueError('GitHub 访问令牌为空')
    create_release_and_upload_file(directory / f'{title}.exe', version, title, sha256, token)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, requests.RequestException) as error:
        sys.exit(f'发布流程未完成：{error}')
