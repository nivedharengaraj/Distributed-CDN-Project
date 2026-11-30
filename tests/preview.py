"""DEVELOPMENT PREVIEW ONLY: fake catalog/cache, no Raft or network retrieval.

Run: python -m tests.preview --scenario populated --port 8010
This is not evidence of real cache, peer, origin, or VM functionality.
"""
import argparse
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi import HTTPException
import uvicorn

from edge.models import ImageRecord
from tests.support import FakeCache, FakeCatalog, application


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("populated", "empty", "broken", "error"), default="populated")
    parser.add_argument("--port", type=int, default=8010)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="cdn-preview-") as directory:
        path = Path(directory) / "fixture.svg"
        path.write_text('<svg xmlns="http://www.w3.org/2000/svg" width="800" height="600" viewBox="0 0 800 600"><rect width="800" height="600" fill="#c5d5c5"/><circle cx="580" cy="160" r="65" fill="#d79752"/><path d="M0 600V430L230 170 490 600" fill="#32634d"/><path d="M230 600L580 280 800 500V600" fill="#73917a"/><text x="36" y="550" fill="white" font-size="22" font-family="sans-serif">DEVELOPMENT FIXTURE / NO REAL CDN RETRIEVAL</text></svg>', encoding="utf-8")
        data = path.read_bytes()
        catalog = FakeCatalog()
        if args.scenario != "empty":
            for index, title in enumerate(("Landscape", "Study in green", "Mountain light"), 1):
                catalog.publish(ImageRecord(id=f"fixture-{index}", title=f"Development fixture — {title}", version=1,
                    content_type="image/svg+xml", size_bytes=len(data), sha256=sha256(data).hexdigest(), origin_key="fixture.svg"), None)
        if args.scenario == "error":
            def unavailable():
                raise HTTPException(status_code=503, detail="Development fixture: catalog unavailable")
            catalog.get_snapshot = unavailable
        cache = None if args.scenario == "broken" else FakeCache(path)
        instance = application(Path(directory), cache=cache, catalog=catalog)
        print("DEVELOPMENT PREVIEW: fake catalog/cache. No distributed retrieval is exercised.", flush=True)
        uvicorn.run(instance, host="127.0.0.1", port=args.port, workers=1, log_level="info")


if __name__ == "__main__":
    main()
