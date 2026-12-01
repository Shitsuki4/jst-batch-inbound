"""Verify the downloaded release archive and installers before publishing them."""
import hashlib
import sys
from pathlib import Path


def verify(root, version):
    entries = {}
    for line in (root / 'SHA256SUMS.txt').read_text(encoding='ascii').splitlines():
        digest, separator, name = line.partition('  ')
        if separator:
            entries.setdefault(name, []).append(digest)

    for relative in (
        f'jst-batch-inbound-desktop-{version}-win-x64.zip',
        f'installer/ReceivingAssistant-{version}-Offline-Setup.exe',
        f'deps-installer/ReceivingAssistant-Deps-{version}-Setup.exe',
        f'upgrade-installer/ReceivingAssistant-{version}-Upgrade-Setup.exe',
    ):
        path = root / relative
        with path.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if entries.get(path.name) != [digest]:
            raise ValueError(f'Expected exactly one matching SHA256 entry for {path.name}')


if __name__ == '__main__':
    verify(Path(sys.argv[1]), sys.argv[2])
