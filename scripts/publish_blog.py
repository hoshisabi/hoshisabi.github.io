#!/usr/bin/env python3
"""
Publish Obsidian vault notes flagged `publish: blog` to the Jekyll blog.

Write a note anywhere in the vault. When it's ready, add front matter:

    ---
    title: "Post title"
    description: "One line for the blog index."
    publish: blog
    date: 2027-01-15        # optional; see "Dates" below
    ---

The note's filename is its slug: `how-to-play-dnd.md` becomes
/blog/how-to-play-dnd/. Use lowercase letters, digits and hyphens.

Run:
    python scripts/publish_blog.py              # write _posts/ and assets
    python scripts/publish_blog.py --dry-run    # show what would change
    python scripts/publish_blog.py --prune      # also delete unflagged posts

Every flagged note is re-rendered on every run, so the output always
matches the vault. The script never commits or pushes; review with
`git status` / `git diff`, then commit.

Conversions:
- [[note]], [[note|text]], [[note#Heading]], [[#Heading]] become links to
  /blog/<slug>/. A link to a note that isn't flagged becomes plain text
  and prints a warning.
- ![[image.png]] (any image in the vault) is copied to
  assets/blog/<slug>/ and becomes a Markdown image. Embedding a note is
  not supported: it becomes plain text with a warning.
- %% Obsidian comments %% are removed, so private notes can stay in a draft.
  (A comment can span lines but must not contain a code fence.)
- > [!note] Title callouts become a blockquote with a bold title.
- ==highlight== becomes <mark>highlight</mark>.
Nothing is converted inside code blocks or inline code.

Dates (in order): the note's `date:` property; else the date of the post
this script already wrote for that slug; else today. The date sorts
/blog/ and shows on the post; it is not part of the URL.

Ownership: posts this script writes carry `generated_by: publish_blog`.
Posts in _posts/ without that marker are left alone. A generated post
whose note is no longer flagged is listed, and deleted only with --prune.

Vault location: $BLOG_VAULT, else ~/Journal.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

# ─── Config ────────────────────────────────────────────────────────────────
SITE_ROOT   = Path(__file__).resolve().parent.parent
POSTS_DIR   = SITE_ROOT / "_posts"
ASSETS_DIR  = SITE_ROOT / "assets" / "blog"
BLOG_URL    = "/blog/"
ASSETS_URL  = "/assets/blog/"
MARKER      = "publish_blog"
FLAG_VALUE  = "blog"

SKIP_DIRS   = {".obsidian", ".trash", ".git", "node_modules"}
IMAGE_EXTS  = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".avif"}
SLUG_RE     = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
POST_RE     = re.compile(r"^(\d{4}-\d{2}-\d{2})-(.+)\.md$")
# Front matter keys that stay in the vault and don't go to the post.
VAULT_ONLY_KEYS = {"publish", "date", "aliases", "cssclasses", "tags"}


# ─── Data ──────────────────────────────────────────────────────────────────
@dataclass
class Note:
    path: Path
    slug: str
    meta: dict
    body: str

    @property
    def title(self) -> str:
        return str(self.meta.get("title") or self.slug.replace("-", " ").capitalize())


@dataclass
class Report:
    written: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ─── Vault scanning ────────────────────────────────────────────────────────
def iter_vault_files(vault: Path):
    for dirpath, dirnames, filenames in os.walk(vault):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            yield Path(dirpath) / name


def split_front_matter(text: str) -> tuple[dict | None, str]:
    """Return (front matter dict or None, body)."""
    if not text.startswith("---"):
        return None, text
    m = re.match(r"^---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, flags=re.S)
    if not m:
        return None, text
    try:
        meta = yaml.safe_load(m.group(1)) or {}
    except yaml.YAMLError:
        return None, text
    if not isinstance(meta, dict):
        return None, text
    return meta, text[m.end():]


def scan_vault(vault: Path, report: Report) -> tuple[dict[str, Note], dict[str, Path], dict[str, list[Path]]]:
    """Return (flagged notes by lowercase note name, all notes by lowercase
    name, images by lowercase filename)."""
    flagged: dict[str, Note] = {}
    all_notes: dict[str, Path] = {}
    images: dict[str, list[Path]] = {}

    for path in iter_vault_files(vault):
        ext = path.suffix.lower()
        if ext in IMAGE_EXTS:
            images.setdefault(path.name.lower(), []).append(path)
            continue
        if ext != ".md":
            continue
        key = path.stem.lower()
        all_notes.setdefault(key, path)

        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if "publish" not in text[:2000]:
            continue
        meta, body = split_front_matter(text)
        if not meta or str(meta.get("publish", "")).strip().lower() != FLAG_VALUE:
            continue

        slug = path.stem
        if not SLUG_RE.match(slug):
            report.errors.append(f"{rel(path, vault)}: filename must be a slug (lowercase letters, digits, hyphens)")
            continue
        if key in flagged:
            report.errors.append(
                f"two flagged notes share the slug '{slug}': "
                f"{rel(flagged[key].path, vault)} and {rel(path, vault)}"
            )
            continue
        if not meta.get("title"):
            report.warnings.append(f"{rel(path, vault)}: no title; using '{slug}'")
        flagged[key] = Note(path=path, slug=slug, meta=meta, body=body)

    return flagged, all_notes, images


def rel(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


# ─── Existing posts ────────────────────────────────────────────────────────
def scan_posts() -> dict[str, tuple[Path, str]]:
    """Generated posts by slug: (path, date string)."""
    found: dict[str, tuple[Path, str]] = {}
    if not POSTS_DIR.is_dir():
        return found
    for path in POSTS_DIR.glob("*.md"):
        m = POST_RE.match(path.name)
        if not m:
            continue
        meta, _ = split_front_matter(path.read_text(encoding="utf-8"))
        if meta and meta.get("generated_by") == MARKER:
            found[m.group(2)] = (path, m.group(1))
    return found


# ─── Conversion ────────────────────────────────────────────────────────────
def anchor(heading: str) -> str:
    """Approximate kramdown's auto-generated header id."""
    s = heading.strip().lower()
    s = re.sub(r"[^a-z0-9 \-_]", "", s)
    s = re.sub(r"^[^a-z]+", "", s)
    return s.replace(" ", "-")


FENCE_RE    = re.compile(r"(^```.*?^```[ \t]*$|^~~~.*?^~~~[ \t]*$)", re.S | re.M)
INLINE_CODE = re.compile(r"(`+)(.+?)\1", re.S)
COMMENT_RE  = re.compile(r"%%.*?%%", re.S)
EMBED_RE    = re.compile(r"!\[\[([^\]\n]+)\]\]")
WIKILINK_RE = re.compile(r"\[\[([^\]\n]+)\]\]")
CALLOUT_RE  = re.compile(r"^(>\s*)\[!(\w+)\][+-]?[ \t]*(.*)$", re.M)
HIGHLIGHT_RE = re.compile(r"==(?=\S)(.+?)(?<=\S)==")


class Converter:
    def __init__(self, note: Note, flagged: dict[str, Note], all_notes: dict[str, Path],
                 images: dict[str, list[Path]], vault: Path, report: Report):
        self.note = note
        self.flagged = flagged
        self.all_notes = all_notes
        self.images = images
        self.vault = vault
        self.report = report
        self.assets: dict[str, Path] = {}   # published filename -> source
        self.where = rel(note.path, vault)

    def convert(self, body: str) -> str:
        parts = FENCE_RE.split(body)
        out = []
        for i, part in enumerate(parts):
            out.append(part if i % 2 else self._convert_prose(part))
        return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip() + "\n"

    def _convert_prose(self, text: str) -> str:
        # Protect inline code spans.
        spans: list[str] = []

        def stash(m: re.Match) -> str:
            spans.append(m.group(0))
            return f"\x00{len(spans) - 1}\x00"

        text = INLINE_CODE.sub(stash, text)
        text = COMMENT_RE.sub("", text)
        text = EMBED_RE.sub(self._embed, text)
        text = WIKILINK_RE.sub(self._link, text)
        text = CALLOUT_RE.sub(self._callout, text)
        text = HIGHLIGHT_RE.sub(r"<mark>\1</mark>", text)
        return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], text)

    @staticmethod
    def _parse_target(inner: str) -> tuple[str, str | None, str | None]:
        target, _, alias = inner.partition("|")
        target, _, heading = target.partition("#")
        return target.strip(), (heading.strip() or None), (alias.strip() or None)

    def _link(self, m: re.Match) -> str:
        target, heading, alias = self._parse_target(m.group(1))
        name = Path(target).stem if target else ""

        if not name:  # [[#Heading]] in the same note
            text = alias or heading or ""
            return f"[{text}](#{anchor(heading)})" if heading else text

        dest = self.flagged.get(name.lower())
        if dest is None:
            known = "a note that isn't flagged" if name.lower() in self.all_notes else "a note that doesn't exist"
            self.report.warnings.append(f"{self.where}: [[{m.group(1)}]] links to {known}; published as plain text")
            return alias or (heading if heading and not target else name)

        url = f"{BLOG_URL}{dest.slug}/" + (f"#{anchor(heading)}" if heading else "")
        text = alias or (f"{dest.title} › {heading}" if heading else dest.title)
        return f"[{text}]({url})"

    def _embed(self, m: re.Match) -> str:
        target, _, alias = self._parse_target(m.group(1))
        filename = Path(target).name
        if Path(filename).suffix.lower() not in IMAGE_EXTS:
            self.report.warnings.append(f"{self.where}: ![[{m.group(1)}]] embeds a note; published as plain text")
            return alias or Path(target).stem

        sources = self.images.get(filename.lower(), [])
        if not sources:
            self.report.errors.append(f"{self.where}: image '{filename}' not found in the vault")
            return ""
        if len(sources) > 1:
            # Prefer one next to the note (Obsidian's ./assets setting).
            near = [p for p in sources if self.note.path.parent in p.parents]
            if len(near) != 1:
                listed = ", ".join(rel(p, self.vault) for p in sources)
                self.report.errors.append(f"{self.where}: image '{filename}' is ambiguous: {listed}")
                return ""
            sources = near

        published = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).lower()
        self.assets[published] = sources[0]
        # A |300 suffix is an Obsidian width, not alt text.
        alt = "" if (alias is None or alias.isdigit() or re.fullmatch(r"\d+x\d+", alias)) else alias
        return f"![{alt}]({ASSETS_URL}{self.note.slug}/{published})"

    @staticmethod
    def _callout(m: re.Match) -> str:
        prefix, kind, title = m.groups()
        return f"{prefix}**{title.strip() or kind.capitalize()}**\n{prefix.rstrip()}"


# ─── Rendering ─────────────────────────────────────────────────────────────
def resolve_date(note: Note, existing: dict[str, tuple[Path, str]], report: Report, vault: Path) -> str:
    raw = note.meta.get("date")
    if raw:
        if isinstance(raw, dt.datetime):
            return raw.date().isoformat()
        if isinstance(raw, dt.date):
            return raw.isoformat()
        try:
            return dt.date.fromisoformat(str(raw).strip()[:10]).isoformat()
        except ValueError:
            report.warnings.append(f"{rel(note.path, vault)}: can't read date '{raw}'; ignoring it")
    if note.slug in existing:
        return existing[note.slug][1]
    return dt.date.today().isoformat()


def render(note: Note, body: str) -> str:
    meta = {k: v for k, v in note.meta.items() if k not in VAULT_ONLY_KEYS}
    meta["title"] = note.title
    meta["generated_by"] = MARKER
    if "{{" in body or "{%" in body:
        # Show {{ }} and {% %} literally. A separator that never occurs makes
        # the excerpt the whole post, so it can't split the raw block.
        body = "{% raw %}\n" + body + "{% endraw %}\n"
        meta["excerpt_separator"] = "<!-- no excerpt -->"
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=1000).strip()
    return f"---\n{front}\n---\n\n{body}"


def write_if_changed(path: Path, data: bytes, dry_run: bool) -> bool:
    if path.exists() and path.read_bytes() == data:
        return False
    if not dry_run:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return True


# ─── Main ──────────────────────────────────────────────────────────────────
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Publish vault notes flagged 'publish: blog' to _posts/.")
    parser.add_argument("--vault", type=Path, default=Path(os.environ.get("BLOG_VAULT", Path.home() / "Journal")))
    parser.add_argument("--dry-run", action="store_true", help="show what would change; write nothing")
    parser.add_argument("--prune", action="store_true", help="delete generated posts whose note is no longer flagged")
    args = parser.parse_args(argv)

    vault: Path = args.vault.expanduser().resolve()
    if not vault.is_dir():
        print(f"vault not found: {vault}", file=sys.stderr)
        return 2

    report = Report()
    flagged, all_notes, images = scan_vault(vault, report)
    existing = scan_posts()

    planned: dict[Path, bytes] = {}
    assets_by_slug: dict[str, dict[str, Path]] = {}
    for note in sorted(flagged.values(), key=lambda n: n.slug):
        conv = Converter(note, flagged, all_notes, images, vault, report)
        body = conv.convert(note.body)
        date = resolve_date(note, existing, report, vault)
        planned[POSTS_DIR / f"{date}-{note.slug}.md"] = render(note, body).encode("utf-8")
        assets_by_slug[note.slug] = conv.assets

    if report.errors:
        for e in report.errors:
            print(f"ERROR   {e}")
        for w in report.warnings:
            print(f"warning {w}")
        print("\nNothing written. Fix the errors above and run again.")
        return 1

    # Posts and images.
    for path, data in planned.items():
        name = rel(path, SITE_ROOT)
        (report.written if write_if_changed(path, data, args.dry_run) else report.unchanged).append(name)
    for slug, assets in assets_by_slug.items():
        for published, src in assets.items():
            dest = ASSETS_DIR / slug / published
            if write_if_changed(dest, src.read_bytes(), args.dry_run):
                report.written.append(rel(dest, SITE_ROOT))

    # Generated posts that this run didn't produce: renamed (date changed) or unflagged.
    flagged_slugs = {n.slug for n in flagged.values()}
    for slug, (path, _) in existing.items():
        if path in planned:
            continue
        name = rel(path, SITE_ROOT)
        if slug in flagged_slugs:  # date changed: the new file replaces this one
            report.deleted.append(name)
            if not args.dry_run:
                path.unlink()
        elif args.prune:
            report.deleted.append(name)
            if not args.dry_run:
                path.unlink()
                shutil.rmtree(ASSETS_DIR / slug, ignore_errors=True)
        else:
            report.stale.append(name)

    # Images no longer embedded by a published post.
    for slug, assets in assets_by_slug.items():
        folder = ASSETS_DIR / slug
        if folder.is_dir():
            for f in folder.iterdir():
                if f.name not in assets:
                    report.deleted.append(rel(f, SITE_ROOT))
                    if not args.dry_run:
                        f.unlink()

    prefix = "would " if args.dry_run else ""
    for w in report.warnings:
        print(f"warning {w}")
    for n in report.written:
        print(f"{prefix}write   {n}")
    for n in report.deleted:
        print(f"{prefix}delete  {n}")
    for n in report.stale:
        print(f"stale   {n}  (note no longer flagged; --prune deletes it)")
    written, deleted = ("would be written", "would be deleted") if args.dry_run else ("written", "deleted")
    print(f"\n{len(flagged)} flagged note(s): {len(report.written)} file(s) {written}, "
          f"{len(report.deleted)} {deleted}, {len(report.unchanged)} post(s) unchanged, "
          f"{len(report.stale)} stale.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
