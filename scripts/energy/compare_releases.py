# scripts/energy/compare_releases.py
"""Compare two processing releases' STAC records to see what a change actually did.

Pairs an operator's Collections of both releases by resolution (e.g. "aeso-pt1h") and
their Items by ID, then counts per field how many records changed, grouped by their change
(only what differs: list elements removed/added, the changed part of a string, how far a
point moved). New Items are grouped by why they were split off (the fields that changed
since their EGE's previous variant). The release tag itself (in IDs, titles, keywords), what
differs on every run anyway (creation time, snapshot, code version) and fields repeating
another one are not counted as changes.

    $ python -m scripts.energy.compare_releases -s aeso -b v0.0.2 -a v0.0.3
    $ python -m scripts.energy.compare_releases -s cen -b v0.1.2 -a v0.1.3 -d 10
"""

import json
import os
import re
from argparse import ArgumentParser, Namespace
from collections import defaultdict
from pathlib import Path
from typing import Any

from rbc.config.loader import load_config
from rbc.config.schema import SCHEMA_REGISTRY
from rbc.energy.utils.processing import STAC_SPLIT_COLS
from rbc.energy.utils.spatial import get_distance_km

COLLECTION = "(collection)"  # the Collection's key among the Items' IDs
MAX_CHANGES = 10  # distinct changes listed per field (most frequent first)
MAX_CHARS = 80  # of a value as listed
CONTEXT = 20  # characters kept around the part of a string that changed

# Fields that differ on every run (time of writing, Icechunk snapshot, code version)
ALWAYS_CHANGING = (
    r"links",
    r"properties\.created",
    r"assets\.\w+\.icechunk:snapshot",
    r"providers\[\d+\]\.processing:software",
)

# Fields that only repeat others (an Item's entity_name, and start_datetime/end_datetime)
REPEATING = (
    r"properties\.title",
    r"(properties|assets\.\w+)\.cube:dimensions\.time\.extent",
)


# ------------------------------------------------------------------
# Entry-points
# ------------------------------------------------------------------
def parse_arguments() -> Namespace:
    """Parse command line arguments.

    Returns:
        argparse.Namespace: Namespace with parsed command line arguments.
    """
    parser = ArgumentParser(description=__doc__)
    parser.add_argument(
        "-s", "--sysop", required=True, help="System operator, e.g. 'aeso'."
    )
    parser.add_argument(
        "-b", "--before", required=True, help="Earlier release, e.g. 'v0.0.2'."
    )
    parser.add_argument(
        "-a", "--after", required=True, help="Later release, e.g. 'v0.0.3'."
    )
    parser.add_argument(
        "--stac-dir",
        type=Path,
        help="Directory of the STAC records. Defaults to '<dst_dir_proc>/stac'.",
    )
    parser.add_argument(
        "-d",
        "--detail",
        type=int,
        default=3,
        help="How many record IDs to list per change. Defaults to 3.",
    )
    parser.add_argument(
        "-i",
        "--ignore",
        nargs="*",
        default=[],
        help="Further field patterns (regex) not to count, e.g. 'geometry.*'.",
    )
    return parser.parse_args()


def main() -> None:
    """Compare both releases' Collections and Items, one resolution at a time."""
    args = parse_arguments()

    if not (stac_dir := args.stac_dir):
        # check config schema - use "access" only when config requires it (e.g. CEN vs AESO)
        access = SCHEMA_REGISTRY[args.sysop].model_fields.get("access")
        no_key = {"access": None} if access and not access.is_required() else {}

        cfg = load_config(source=args.sysop, overrides=no_key)
        stac_dir = Path(cfg.paths.dst_dir_proc, "stac")  # type: ignore[attr-defined]

    ignored = re.compile(
        rf"^({'|'.join([*ALWAYS_CHANGING, *REPEATING, *args.ignore])})"
    )

    # resolution (e.g. "aeso-pt1h") → the Collection directory of each release
    dirs: dict[str, dict[str, Path]] = defaultdict(dict)
    for release in (args.before, args.after):
        for path in stac_dir.glob(f"{args.sysop}-*__{release}"):
            dirs[path.name.removesuffix(f"__{release}")][release] = path

    if not dirs:
        raise SystemExit(f"No STAC records of '{args.sysop}' in {stac_dir}.")

    for resolution, by_release in sorted(dirs.items()):
        print(f"\n{'=' * 78}\n{resolution}: {args.before} → {args.after}\n{'=' * 78}")
        if len(by_release) < 2:
            print(f"  only in {', '.join(by_release)}")
            continue

        # every record of a release flattened to {field: value}, the release masked
        records: list[dict[str, dict[str, Any]]] = []
        for release in (args.before, args.after):
            directory = by_release[release]
            files = {COLLECTION: Path(directory, "collection.json")}
            files |= {
                p.stem: p for p in sorted(Path(directory, "items").glob("*.json"))
            }
            records.append(
                {
                    rid: flatten(json.loads(path.read_text()), "", release)
                    for rid, path in files.items()
                }
            )
        before, after = records

        new, gone = sorted(set(after) - set(before)), sorted(set(before) - set(after))
        print(
            f"  Items  {len(before) - 1:>6} → {len(after) - 1:>6}  "
            f"({len(new)} new, {len(gone)} gone)"
        )
        if gone:
            print(f"    gone: {list_ids(gone, args.detail)}")

        # why each new Item exists: what changed since its EGE's previous variant
        # (variants: EGE ID → its Items by start)
        variants: dict[str, list[str]] = defaultdict(list)
        for rid in sorted(
            set(after) - {COLLECTION},
            key=lambda rid: after[rid]["properties.start_datetime"],
        ):
            ege_id = after[rid].get("assets.data.icechunk:entity_id", rid)
            variants[ege_id].append(rid)
        previous = {
            rid: prev for rids in variants.values() for prev, rid in zip(rids, rids[1:])
        }
        reasons: dict[str, list[str]] = defaultdict(list)
        for rid in new:
            if rid not in previous:
                reasons["new EGE"].append(rid)
                continue
            split_by = [
                col
                for col in STAC_SPLIT_COLS
                if after[rid].get(f"properties.energy:{col}")
                != after[previous[rid]].get(f"properties.energy:{col}")
            ]
            reasons[f"split by {', '.join(split_by)}"].append(rid)
        for reason, rids in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
            print(f"    {len(rids)}× {reason}\n        {list_ids(rids, args.detail)}")

        # field → [(record ID, before, after)] for every record in both releases
        changes: dict[str, list[tuple[str, Any, Any]]] = defaultdict(list)
        for rid in sorted(set(before) & set(after)):
            b, a = before[rid], after[rid]
            for field in sorted(set(b) | set(a)):
                if not ignored.match(field) and b.get(field) != a.get(field):
                    changes[field].append((rid, b.get(field), a.get(field)))

        changed = {rid for diffs in changes.values() for rid, *_ in diffs}
        print(
            f"  changed records  {len(changed)} of {len(set(before) & set(after))}"
            f"{' (incl. the Collection)' * (COLLECTION in changed)}"
        )
        shared = len(set(before) & set(after))

        # fields every Item gained or lost: named only, as listing their values says little
        for label, side in (("new", 1), ("gone", 2)):
            fields = [
                field
                for field, diffs in changes.items()
                if 0 < len({rid for rid, *_ in diffs} - {COLLECTION}) == shared - 1
                and all(diff[side] is None for diff in diffs)
            ]
            if fields:
                print(f"\n  {label} on all {shared - 1} Items (values not listed):")
            for field in fields:
                print(f"    {field}")
                del changes[field]

        for field, diffs in sorted(changes.items(), key=lambda kv: -len(kv[1])):
            # change (only what differs) → the records changed that way
            groups: dict[str, list[str]] = defaultdict(list)
            for rid, b, a in diffs:
                # coordinates (geometry, bbox): their numbers in order, as (lon, lat)
                numbers: list[list[Any]] = []
                for value in (b, a):
                    flat, stack = [], [value]
                    while stack:
                        v = stack.pop()
                        if isinstance(v, list):
                            stack.extend(reversed(v))
                        else:
                            flat.append(v)
                    numbers.append(flat)
                is_coords = (
                    isinstance(b, list)
                    and isinstance(a, list)
                    and all(
                        isinstance(v, (int, float)) for v in numbers[0] + numbers[1]
                    )
                )

                if is_coords and len(numbers[0]) == len(numbers[1]):
                    km = max(
                        get_distance_km((bn[i + 1], bn[i]), (an[i + 1], an[i])) or 0.0
                        for bn, an in [numbers]
                        for i in range(0, len(bn) - 1, 2)
                    )
                    change = f"moved up to {km:,.1f} km"
                elif is_coords:
                    change = f"{len(numbers[0]) // 2} → {len(numbers[1]) // 2} points"
                elif isinstance(b, list) and isinstance(a, list):
                    change = " ".join(
                        [
                            f"- {json.dumps(v, ensure_ascii=False)}"
                            for v in b
                            if v not in a
                        ]
                        + [
                            f"+ {json.dumps(v, ensure_ascii=False)}"
                            for v in a
                            if v not in b
                        ]
                    )
                    change = change or "reordered"
                elif isinstance(b, str) and isinstance(a, str):
                    # cut the shared start and end, keeping some context around the rest
                    start = len(os.path.commonprefix([b, a]))
                    end = len(os.path.commonprefix([b[start:][::-1], a[start:][::-1]]))
                    parts = [
                        ("…" if start > CONTEXT else "")
                        + s[max(start - CONTEXT, 0) : len(s) - max(end - CONTEXT, 0)]
                        + ("…" if end > CONTEXT else "")
                        for s in (b, a)
                    ]
                    change = " → ".join(
                        json.dumps(p, ensure_ascii=False)[:MAX_CHARS] for p in parts
                    )
                else:
                    change = " → ".join(
                        "(none)"
                        if v is None
                        else json.dumps(v, ensure_ascii=False)[:MAX_CHARS]
                        for v in (b, a)
                    )
                groups[change].append(rid)

            print(f"\n  {field}: {len(diffs)} of {shared}")
            ranked = sorted(groups.items(), key=lambda kv: -len(kv[1]))
            for change, rids in ranked[:MAX_CHANGES]:
                listed = "all" if len(rids) == shared else list_ids(rids, args.detail)
                print(f"    {len(rids)}× {change}\n        {listed}")
            if len(ranked) > MAX_CHANGES:
                print(f"    … +{len(ranked) - MAX_CHANGES} other changes")


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------
def list_ids(rids: list[str], detail: int) -> str:
    """List the first record IDs, and how many more there are.

    Args:
        rids (list[str]): The record IDs.
        detail (int): How many of them to list.

    Returns:
        str: The list, e.g. "cen-10, cen-100, cen-101, … +12".
    """
    more = f", … +{len(rids) - detail}" if len(rids) > detail else ""
    return ", ".join(rids[:detail]) + more


def flatten(value: Any, path: str, release: str) -> dict[str, Any]:
    """Flatten a STAC record into {field path: value}, with the release tag masked.

    Lists of objects (e.g. providers) are flattened by position; other lists (e.g.
    hybrid fuel types, coordinates) are compared as a whole.

    Args:
        value (Any): The record, or a part of it.
        path (str): The part's field path, e.g. "properties.energy:fuel_type".
        release (str): The record's release, replaced by "{release}" in every string.

    Returns:
        dict[str, Any]: Map of field path → its value.
    """
    if isinstance(value, dict):
        fields: dict[str, Any] = {}
        for key, sub in value.items():
            fields |= flatten(sub, f"{path}.{key}" if path else key, release)
        return fields
    if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        fields = {}
        for i, sub in enumerate(value):
            fields |= flatten(sub, f"{path}[{i}]", release)
        return fields
    if isinstance(value, str):
        return {path: value.replace(release, "{release}")}
    if isinstance(value, list):
        return {
            path: [
                v.replace(release, "{release}") if isinstance(v, str) else v
                for v in value
            ]
        }
    return {path: value}


if __name__ == "__main__":
    main()
