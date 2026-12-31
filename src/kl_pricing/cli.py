"""Command line: kl-pricing {pull,recommend,nightly} <property-key>."""
from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from .advertised import load_ads
from .config import DATA_DIR, load_config
from .pull import latest_snapshot, load_lead_events, load_leads, load_rentcast, pull_entrata, pull_leads, pull_rentcast
from .recommend import recommend
from .report import write_outputs


def _load(path: Path, name: str):
    return json.loads((path / f"{name}.json").read_text())


def run_recommend(key: str, as_of: date | None = None, data_dir: Path = DATA_DIR) -> Path:
    cfg = load_config(key)
    snap = latest_snapshot(cfg, data_dir)
    today = as_of or date.fromisoformat(snap.name)
    ads_date, ads = load_ads(cfg.key, today, data_dir)
    rec = recommend(cfg, _load(snap, "units"), _load(snap, "leases"), _load(snap, "specials"),
                    load_rentcast(cfg, data_dir), today, leads=load_leads(cfg, data_dir),
                    lead_events=load_lead_events(cfg, data_dir),
                    charges=_load(snap, "charges") if (snap / "charges.json").exists() else None, ads=ads, ads_date=ads_date)
    return write_outputs(cfg, rec, data_dir)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="kl-pricing")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, help_ in (("pull", "pull Entrata and (if cache expired) RentCast"),
                        ("recommend", "price from the latest snapshot and cached comps"),
                        ("nightly", "pull, then recommend")):
        s = sub.add_parser(name, help=help_)
        s.add_argument("property", help="property key, e.g. alverton")
        if name != "recommend":
            s.add_argument("--offline-rentcast", action="store_true", help="never call RentCast; use cache only")
            s.add_argument("--force-rentcast", action="store_true", help="refresh RentCast even if cache is fresh")
            s.add_argument("--skip-rentcast", action="store_true")
    s = sub.add_parser("site", help="build the static web page (docs/site) from the latest recommendations")
    s.add_argument("properties", nargs="+")
    args = ap.parse_args(argv)
    if args.cmd == "site":
        from .site import build_site
        print(f"Site: {build_site(args.properties)}")
        return
    cfg = load_config(args.property)
    if args.cmd in ("pull", "nightly"):
        snap = pull_entrata(cfg)
        print(f"Entrata snapshot: {snap}")
        print("Entrata traffic:", json.dumps(pull_leads(cfg)))
        if not args.skip_rentcast:
            print("RentCast:", json.dumps(pull_rentcast(cfg, force=args.force_rentcast, offline=args.offline_rentcast)))
    if args.cmd in ("recommend", "nightly"):
        print(f"Recommendation: {run_recommend(args.property)}")
    if args.cmd == "nightly":
        from .site import build_site
        print(f"Site: {build_site([args.property])}")


if __name__ == "__main__":
    main()
