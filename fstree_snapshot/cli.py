"""Command-line interface.

    fstree-snapshot init    <store>
    fstree-snapshot create  <store> <source> [--parent <id>] [--one-file-system]
    fstree-snapshot list    <store>
    fstree-snapshot show    <store> <id>
    fstree-snapshot plan    <store> <id> <dest> --select <path> --strategy <s>
    fstree-snapshot compare <store> <id> <dest> --select <path>
    fstree-snapshot restore <store> <id> <dest> --select <path> [--strategy s]
                            [--resume <restore-id>] [--dry-run]
    fstree-snapshot restores <store>            # list restore journals
    fstree-snapshot journal  <store> <restore-id>
    fstree-snapshot gc      <store> [--apply]
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .errors import SnapshotError, RestoreError
from .model import Entry
from .restore import STRATEGIES, STRATEGY_INPLACE, STRATEGY_SWITCH, compare_strategies, Planner
from .restorer import Journal, Restorer
from .snapshot import create_snapshot, open_manifest
from .store import Repository


def _human(n: int) -> str:
    step = 1024.0
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(n) < step or unit == "TiB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= step
    return str(n)


def _exclude_patterns(patterns: list[str]):
    import fnmatch

    def add(path: str, rel: str) -> bool:
        for pat in patterns:
            if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
                return True
        return False

    return add


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------

def cmd_init(args) -> int:
    repo = Repository.create(args.store)
    print(f"created store {repo.root}")
    return 0


def cmd_create(args) -> int:
    repo = Repository.open(args.store)
    exclude = _exclude_patterns(args.exclude or [])
    with repo.lock():
        parent_id = args.parent
        if parent_id == "latest":
            parent_id = repo.latest_snapshot()
        snap_id, manifest = create_snapshot(
            repo,
            args.source,
            parent_id=parent_id,
            one_file_system=args.one_file_system,
            exclude=exclude,
        )
    _print_snapshot_summary(snap_id, manifest)
    if manifest.stats.get("warnings"):
        for w in manifest.stats["warnings"]:
            print(f"warning: {w}", file=sys.stderr)
    return 0


def _print_snapshot_summary(snap_id: str, manifest) -> None:
    s = manifest.stats
    print(f"snapshot {snap_id}")
    print(f"  source      {manifest.root}")
    print(f"  parent      {manifest.parent or '-'}")
    print(
        "  entries     "
        f"{len(manifest.entries)} "
        f"({s.get('dirs', 0)} dirs, {s.get('files', 0)} files, "
        f"{s.get('symlinks', 0)} symlinks, {s.get('specials', 0)} special)"
    )
    print(f"  hardlinked  {s.get('hardlinked_files', 0)} names")
    print(f"  logical     {_human(manifest.logical_size())}")
    print(f"  stored      {_human(manifest.stored_bytes())} unique")
    print(
        f"  readers     read {_human(s.get('bytes_stored', 0))} new, "
        f"reused {_human(s.get('bytes_reused', 0))}"
    )
    if s.get("sparse_files"):
        print(
            f"  sparse      {s['sparse_files']} files, "
            f"{_human(s.get('holes_bytes', 0))} in holes"
        )


def cmd_list(args) -> int:
    repo = Repository.open(args.store)
    import json as _json

    ids = repo.snapshot_ids()
    if not ids:
        print("no snapshots")
        return 0
    for sid in ids:
        meta_path = os.path.join(repo.snapshot_dir(sid), "meta.json")
        try:
            with open(meta_path, "rb") as fp:
                meta = _json.load(fp)
        except (OSError, ValueError):
            meta = {}
        print(
            f"{sid}  entries={meta.get('entries', '?'):>6}  "
            f"parent={meta.get('parent') or '-':<20}  {meta.get('label', '')}"
        )
    return 0


def cmd_show(args) -> int:
    repo = Repository.open(args.store)
    manifest = open_manifest(repo, args.id)
    _print_snapshot_summary(args.id, manifest)
    if args.paths:
        for entry in manifest.sorted_entries():
            if not any(
                entry.path == p or entry.path.startswith(p.rstrip("/") + "/")
                for p in args.paths
            ):
                continue
            _print_entry(entry)
    return 0


def _print_entry(entry: Entry) -> None:
    if entry.is_file:
        extra = f" size={entry.size}"
        if entry.extents.chunks:
            extra += f" chunks={len(entry.extents.chunks)}"
        if entry.link_to:
            extra += f" -> {entry.link_to}"
    elif entry.is_symlink:
        extra = f" -> {entry.symlink_target}"
    else:
        extra = ""
    print(f"{oct(entry.mode)} {entry.kind} {entry.path or '.'}{extra}")


def cmd_plan(args) -> int:
    repo = Repository.open(args.store)
    manifest = open_manifest(repo, args.id)
    plan = Planner(manifest, args.dest, strategy=args.strategy).plan(args.select)
    _print_plan(plan)
    return 0 if plan.can_run() else 3


def _print_plan(plan) -> None:
    counts = plan.counts()
    print(f"strategy  {plan.strategy}")
    print(f"dest      {plan.dest_root}")
    print(f"select    {plan.selections}")
    print(
        "actions   "
        + ", ".join(f"{k}={v}" for k, v in counts.items() if v)
    )
    print(f"write     {_human(plan.bytes_to_write())}")
    if plan.conflicts:
        print("CONFLICTS (restore will refuse to run):")
        for a in plan.conflicts:
            print(f"  {a.path}")
    for a in plan.actions:
        if a.role == "ancestor" and a.need == "ok":
            continue
        print(f"  {a.need:<8} {a.role:<10} {a.path or '.'}")


def cmd_compare(args) -> int:
    repo = Repository.open(args.store)
    manifest = open_manifest(repo, args.id)
    plan_inplace = Planner(manifest, args.dest, strategy=STRATEGY_INPLACE).plan(args.select)
    plan_switch = Planner(manifest, args.dest, strategy=STRATEGY_SWITCH).plan(args.select)
    result = compare_strategies(plan_inplace, plan_switch)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    for name in ("in-place", "switch"):
        block = result[name]
        print(f"{name}:")
        print(f"  peak extra space   {_human(block['peak_extra_bytes'])}")
        print(f"  payload written    {_human(block['payload_bytes'])}")
        print(f"  inodes written     {block['inodes_to_write']} ({block['actions']} paths)")
        print(f"  visibility         {block['visibility']}")
        print(f"  dest untouched     {block['destination_untouched_until']}")
        print(f"  on abort           {block['abort_state']}")
        print(f"  ext. hardlinks     {'preserved' if block['preserves_external_hardlinks'] else 'broken'}")
    print("delta:")
    print(
        f"  switch needs {_human(result['delta']['extra_peak_bytes_switch_minus_inplace'])} "
        "more peak space than in-place"
    )
    print(f"  {result['delta']['visibility_tradeoff']}")
    return 0


def cmd_restore(args) -> int:
    repo = Repository.open(args.store)
    manifest = open_manifest(repo, args.id)
    restorer = Restorer(repo, manifest, snap_id=args.id, staging_root=args.staging)
    if args.dry_run:
        if args.resume:
            raise RestoreError(
                "--dry-run cannot be combined with --resume; resume always executes"
            )
        plan = restorer.plan(args.dest, args.select, strategy=args.strategy)
        _print_plan(plan)
        return 0 if plan.can_run() else 3
    journal = restorer.run(
        args.dest,
        args.select,
        strategy=args.strategy,
        journal_id=args.resume,
    )
    print(f"restore {journal.id}: {journal.data['phase']}")
    print(f"  journal  {journal.path}")
    states = journal.summary()["states"]
    print("  paths    " + ", ".join(f"{k}={v}" for k, v in sorted(states.items())))
    for w in restorer.last_warnings:
        print(f"warning: {w}", file=sys.stderr)
    return 0


def cmd_restores(args) -> int:
    repo = Repository.open(args.store)
    if not os.path.isdir(repo.restores):
        print("no restores")
        return 0
    for rid in sorted(os.listdir(repo.restores)):
        path = os.path.join(repo.restores, rid, "journal.json")
        if not os.path.isfile(path):
            continue
        try:
            j = Journal.load(repo, rid)
        except RestoreError as exc:
            print(f"{rid}  <unreadable: {exc}>")
            continue
        s = j.summary()
        print(
            f"{rid}  phase={s['phase']:<8} strategy={s['strategy']:<8} "
            f"snap={s['snap_id'] or '-'} dest={s['dest_root']}"
        )
        if s.get("error"):
            print(f"    error: {s['error']}")
    return 0


def cmd_journal(args) -> int:
    repo = Repository.open(args.store)
    journal = Journal.load(repo, args.restore_id)
    print(json.dumps(journal.summary(), indent=2))
    return 0


def cmd_gc(args) -> int:
    repo = Repository.open(args.store)
    victims = repo.gc_objects(dry_run=not args.apply)
    total = sum(os.path.getsize(p) for p in victims if os.path.exists(p))
    if args.apply:
        print(f"removed {len(victims)} unreferenced objects ({_human(total)})")
    else:
        print(
            f"would remove {len(victims)} unreferenced objects ({_human(total)}); "
            "pass --apply to delete"
        )
    return 0


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="fstree-snapshot",
        description="Snapshot and selectively restore file trees, preserving "
        "hardlinks, sparse extents and permissions.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("init", help="create a new store")
    s.add_argument("store")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("create", help="snapshot a directory")
    s.add_argument("store")
    s.add_argument("source")
    s.add_argument("--parent", help="snapshot id ('latest' allowed) for incremental reuse")
    s.add_argument("--one-file-system", action="store_true")
    s.add_argument("--exclude", action="append", default=[], metavar="GLOB")
    s.set_defaults(func=cmd_create)

    s = sub.add_parser("list", help="list snapshots")
    s.add_argument("store")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("show", help="show a manifest")
    s.add_argument("store")
    s.add_argument("id")
    s.add_argument("--path", dest="paths", action="append", default=[], metavar="PREFIX")
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("plan", help="show what a restore would do")
    s.add_argument("store")
    s.add_argument("id")
    s.add_argument("dest")
    s.add_argument("--select", action="append", default=[], metavar="PATH")
    s.add_argument("--strategy", choices=STRATEGIES, default=STRATEGY_SWITCH)
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("compare", help="compare in-place and switch strategies")
    s.add_argument("store")
    s.add_argument("id")
    s.add_argument("dest")
    s.add_argument("--select", action="append", default=[], metavar="PATH")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_compare)

    s = sub.add_parser("restore", help="restore selected paths")
    s.add_argument("store")
    s.add_argument("id")
    s.add_argument("dest")
    s.add_argument("--select", action="append", default=[], metavar="PATH")
    s.add_argument("--strategy", choices=STRATEGIES, default=STRATEGY_SWITCH)
    s.add_argument("--resume", metavar="RESTORE_ID")
    s.add_argument("--dry-run", action="store_true")
    s.add_argument("--staging", help="staging directory on the destination filesystem")
    s.set_defaults(func=cmd_restore)

    s = sub.add_parser("restores", help="list restore journals")
    s.add_argument("store")
    s.set_defaults(func=cmd_restores)

    s = sub.add_parser("journal", help="show one restore journal summary")
    s.add_argument("store")
    s.add_argument("restore_id")
    s.set_defaults(func=cmd_journal)

    s = sub.add_parser("gc", help="find or remove unreferenced chunk objects")
    s.add_argument("store")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_gc)
    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (SnapshotError, RestoreError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


def entrypoint() -> None:
    sys.exit(main())
