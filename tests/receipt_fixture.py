import os
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ci'))
import signed_receipt as signed


class ReceiptKey:
    def __init__(self, directory, signer='host-fixture'):
        self.signer = signer
        self.key = directory / 'receipt-key'
        subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', self.key], check=True,
                       capture_output=True, env={'PATH': os.defpath})
        self.allowed = directory / 'allowed-signers'
        self.allowed.write_text(signer + ' ' + self.key.with_suffix('.pub').read_text())
        self.allowed.chmod(0o644)

    def envelope(self, receipt, target):
        payload = {'schema': signed.NAMESPACE, **target, 'signer': self.signer, 'receipt': receipt}
        signature = signed.crypto(['ssh-keygen', '-Y', 'sign', '-n', signed.NAMESPACE, '-f', str(self.key)],
                                  signed.canonical(payload))
        return signed.canonical({**payload, 'signature': signature.decode()}).decode()
