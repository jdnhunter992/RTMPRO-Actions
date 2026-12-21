"""No-submit scan of persisted signals. Counts only in the public Actions log."""
from collections import Counter
import json
import os
import tempfile

from cbb_depth import scan
from cbb_state import StateStore, key_material


def main():
    with tempfile.TemporaryDirectory() as work:
        store = StateStore(work, os.environ["GITHUB_REPOSITORY"],os.environ["GH_TOKEN"],key_material())
        root = store.restore()
        path = root/"exchange-watches.json"
        watches = json.loads(path.read_text()) if path.exists() else {}
        counts = Counter(watches=len(watches))
        for item in watches.values():
            results = scan(item, counts)
            if results:
                counts["paper_ready"] += 1
        print("::notice::CBB depth scan",dict(counts))


if __name__ == "__main__":
    main()
