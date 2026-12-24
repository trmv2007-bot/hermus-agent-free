"""obsidian commands - export Rover Markdown into an Obsidian vault, or import inbox notes.

``rover obsidian preview``                     show the five files an export would write (writes nothing)
``rover obsidian export --vault DIR``          preview the export against an existing vault folder
``rover obsidian export --vault DIR --apply``  write the files under ``<vault>/Rover/``
``rover obsidian import --vault DIR``          preview Markdown from ``<vault>/Rover/Inbox`` as notes
``rover obsidian import --vault DIR --apply``  save those entries through the existing notes store

Preview is the default for every subcommand; only ``--apply`` writes.
"""

from __future__ import annotations

from ._common import CLIContext
from ._spec import Command, no_action


def _configure_obsidian(subparsers) -> None:
    parser = subparsers.add_parser(
        "obsidian", help="Export Rover Markdown to an Obsidian vault, or import inbox notes"
    )
    sub = parser.add_subparsers(dest="obsidian_action")
    sub.add_parser("preview", help="Show the files an export would write (writes nothing)")

    export = sub.add_parser("export", help="Preview or write Rover Markdown into a vault folder")
    export.add_argument("--vault", required=True, help="Path to your Obsidian vault folder")
    export.add_argument("--apply", action="store_true", help="Write the files (without this it is a preview)")

    imp = sub.add_parser("import", help="Preview or save Markdown from <vault>/Rover/Inbox as notes")
    imp.add_argument("--vault", required=True, help="Path to your Obsidian vault folder")
    imp.add_argument("--apply", action="store_true", help="Save the entries as notes (without this it is a preview)")


def _run_obsidian(args, ctx: CLIContext) -> int | None:
    from core import obsidian_export as obsidian

    action = getattr(args, "obsidian_action", None)
    if action == "preview":
        files = obsidian.build_export()
        for path, text in files.items():
            print(f"  {path}  ({len(text.encode('utf-8'))} bytes)")
        print("Nothing was written. Use `rover obsidian export --vault <folder> --apply` to write these files.")
        return 0

    if action == "export":
        try:
            result = obsidian.export_to_vault(args.vault, apply=bool(args.apply), dry_run=not args.apply)
        except ValueError as exc:
            print(f"Not exported: {exc}")
            return 1
        except OSError:
            print("Not exported: the vault could not be written (it may be read-only or in use).")
            return 1
        for item in result["planned"]:
            print(f"  {item['action']:9s} {item['path']}  ({item['bytes']} bytes)")
        if result["applied"]:
            tail = f"; {len(result['skipped'])} already up to date" if result["skipped"] else ""
            print(f"Wrote {len(result['written'])} file(s) under {result['folder']}/ in the vault{tail}.")
        else:
            print("Preview only - nothing was written. Add --apply to write these files.")
        return 0

    if action == "import":
        try:
            obsidian.resolve_vault(args.vault)
        except ValueError as exc:
            print(f"Not imported: {exc}")
            return 1
        entries = obsidian.parse_import(obsidian.read_inbox(args.vault))
        if not entries:
            print("No Markdown entries found in Rover/Inbox.")
            return 0
        if not args.apply:
            for entry in entries:
                print(f"  {entry['source']}: {entry['text']}")
            print("Preview only - nothing was saved. Add --apply to save these as notes.")
            return 0

        from core.notes import Notes, NotesStorageError, notes

        try:
            existing = {
                str(row.get("text") or "").strip().lower()
                for row in Notes(notes.path).list(limit=500)
                if isinstance(row, dict)
            }
        except Exception:  # noqa: BLE001 - an unreadable notes list means nothing is known to be saved
            existing = set()
        saved = skipped = 0
        try:
            for entry in entries:
                key = entry["text"].strip().lower()
                if key in existing:
                    skipped += 1
                    continue
                notes.add(entry["text"])
                existing.add(key)
                saved += 1
        except NotesStorageError:
            print("Not saved: your notes file could not be written.")
            return 1
        print(f"Saved {saved} note(s); skipped {skipped} already in notes.")
        return 0

    no_action(ctx, "obsidian")
    return 0


COMMANDS: tuple[Command, ...] = (
    Command(
        name="obsidian",
        help="Export Rover Markdown to an Obsidian vault, or import inbox notes",
        configure=_configure_obsidian,
        run=_run_obsidian,
    ),
)

__all__ = ["COMMANDS"]
