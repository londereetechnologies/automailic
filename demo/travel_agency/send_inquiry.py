"""Deliver one of the demo customer emails into the agency's sandbox mailbox.

    .venv/bin/python demo/travel_agency/send_inquiry.py smith-first-trip
    .venv/bin/python demo/travel_agency/send_inquiry.py --list

The running demo server picks it up within a second or two (start the server first:
mail already in the inbox when a mailbox is first watched is treated as history).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from inquiries import AGENCY_ADDRESS, INQUIRIES, build_message  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inquiry", nargs="?", help="which email to send (see --list)")
    parser.add_argument("--home", default="~/.automailic-demo", help="demo workspace directory")
    parser.add_argument("--list", action="store_true", help="list the available emails")
    args = parser.parse_args()
    if args.list or not args.inquiry:
        for key, spec in INQUIRIES.items():
            print(f"{key:22} {spec['from']:55} {spec['subject']}")
        return
    if args.inquiry not in INQUIRIES:
        raise SystemExit(f"unknown inquiry {args.inquiry!r}; use --list")

    from automailic.drivers.local import deliver_local_message

    root = Path(args.home).expanduser().resolve() / "data" / "local-mail"
    message = build_message(args.inquiry)
    provider_id = deliver_local_message(root, AGENCY_ADDRESS, message, fresh=True)
    print(f"delivered {args.inquiry!r} to {AGENCY_ADDRESS} (message {provider_id})")


if __name__ == "__main__":
    main()
