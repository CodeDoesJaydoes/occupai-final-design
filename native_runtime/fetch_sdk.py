"""Fetch the matching official ONNX Runtime C/C++ release into this project."""
import hashlib
import json
from pathlib import Path
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parent
VERSION = '1.24.4'
NAME = f'onnxruntime-osx-arm64-{VERSION}.tgz'


def main():
    api = f'https://api.github.com/repos/microsoft/onnxruntime/releases/tags/v{VERSION}'
    request = urllib.request.Request(api, headers={'User-Agent': 'OccupAI-native-runtime'})
    release = json.load(urllib.request.urlopen(request, timeout=30))
    asset = next(a for a in release['assets'] if a['name'] == NAME)
    archive = ROOT / 'vendor' / NAME
    urllib.request.urlretrieve(asset['browser_download_url'], archive)
    actual = hashlib.sha256(archive.read_bytes()).hexdigest()
    if asset.get('digest'):
        assert asset['digest'] == 'sha256:' + actual
    with tarfile.open(archive) as package:
        package.extractall(ROOT / 'vendor', filter='data')
    (ROOT / 'vendor/sdk_receipt.json').write_text(json.dumps({
        'version': VERSION, 'source': asset['browser_download_url'],
        'sha256': actual, 'publisher_digest': asset.get('digest'),
    }, indent=2) + '\n')
    print('SDK_DOWNLOADED', archive, flush=True)


if __name__ == '__main__':
    main()
