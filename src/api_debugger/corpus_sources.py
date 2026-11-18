"""Read only approved sources from a versioned, local corpus manifest."""

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
import yaml

MAX_SOURCE_BYTES = 512 * 1024
HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


class CorpusError(ValueError):
    """A fixed code safe to report at the CLI boundary."""


def digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


class CorpusEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(min_length=1, max_length=256, pattern=r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*$")
    format: Literal["markdown", "openapi"]
    title: str = Field(min_length=1, max_length=160)
    revision: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
    api_version: str = Field(pattern=r"^v[1-9][0-9]*$", max_length=12)
    access_scope: Literal["public"]
    supersedes_revision: str | None = Field(
        default=None, min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$",
    )

    @model_validator(mode="after")
    def validate_entry(self) -> Self:
        path = PurePosixPath(self.path)
        extensions = (".md",) if self.format == "markdown" else (".yaml", ".yml", ".json")
        if (path.as_posix() != self.path or ".." in path.parts or path.suffix not in extensions
                or not self.title.strip() or not self.title.isprintable()
                or self.supersedes_revision == self.revision):
            raise ValueError("invalid corpus entry")
        return self


class CorpusManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schema_version: Literal[1]
    documents: list[CorpusEntry] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique_sources(self) -> Self:
        if len({entry.path for entry in self.documents}) != len(self.documents):
            raise ValueError("duplicate corpus source")
        return self


class CorpusLoader(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError("YAML aliases are unsupported")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError("duplicate YAML key")
        return mapping


@dataclass(frozen=True)
class Section:
    anchor: str
    title: str
    body: str


@dataclass(frozen=True)
class Document:
    id: str
    entry: CorpusEntry
    source_path: str
    checksum: str
    sections: tuple[Section, ...]


def read_source(path: Path) -> bytes:
    with path.open("rb") as source:
        content = source.read(MAX_SOURCE_BYTES + 1)
    if not content or len(content) > MAX_SOURCE_BYTES or b"\x00" in content:
        raise ValueError("invalid source size or content")
    return content


def load_corpus(path: Path) -> list[Document]:
    try:
        path = path.resolve(strict=True)
        manifest = CorpusManifest.model_validate(yaml.load(read_source(path), Loader=CorpusLoader))
    except (OSError, ValueError, yaml.YAMLError, RuntimeError):
        raise CorpusError("invalid_corpus_manifest") from None

    root = path.parent / "corpus"
    documents = []
    for entry in sorted(manifest.documents, key=lambda item: item.path):
        try:
            source = root / entry.path
            if source.resolve(strict=True) != source or not source.is_file():
                raise ValueError("source must be inside the approved corpus without symlinks")
            raw = read_source(source)
            text = raw.decode("utf-8")
            parse = markdown_sections if entry.format == "markdown" else openapi_sections
            sections = tuple(parse(text))
            if not sections:
                raise ValueError("empty corpus source")
        except (OSError, ValueError, TypeError, yaml.YAMLError, RuntimeError):
            raise CorpusError("invalid_corpus_source") from None
        checksum = hashlib.sha256(raw).hexdigest()
        source_path = f"corpus/{entry.path}"
        document_id = digest([source_path, entry.model_dump(), checksum])
        documents.append(Document(document_id, entry, source_path, checksum, sections))
    return documents


def markdown_sections(text: str) -> Iterator[Section]:
    title = ""
    anchor = ""
    body = []
    parents: list[tuple[int, str]] = []
    used: set[str] = set()
    fence: str | None = None

    def heading(level: int, label: str) -> tuple[str, str]:
        slug = re.sub(r"[^\w\- ]", "", label.lower()).replace(" ", "-") or "section"
        unique = slug
        suffix = 1
        while unique in used:
            unique = f"{slug}-{suffix}"
            suffix += 1
        used.add(unique)
        while parents and parents[-1][0] >= level:
            parents.pop()
        parents.append((level, label))
        return "#" + unique, " / ".join(label for _, label in parents)

    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", stripped)
        if fence:
            body.append(line)
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = None
            continue
        if marker:
            fence = marker[1]
            body.append(line)
            continue
        atx = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$", stripped)
        setext = re.fullmatch(r" {0,3}(=+|-+)[ \t]*", stripped)
        if atx:
            level, label = len(atx[1]), re.sub(r"\s+#+$", "", atx[2])
        elif setext and body and body[-1].strip() and not body[-1].startswith(("    ", "\t")):
            level, label = (1 if setext[1][0] == "=" else 2), body.pop().strip()
        else:
            body.append(line)
            continue
        if content := "".join(body).strip():
            yield Section(anchor, title, content)
        anchor, title = heading(level, label)
        body.clear()

    if content := "".join(body).strip():
        yield Section(anchor, title, content)


def openapi_sections(text: str) -> Iterator[Section]:
    document = yaml.load(text, Loader=CorpusLoader)
    if not isinstance(document, dict) or not re.fullmatch(r"3\.[01]\.[0-9]+", str(document.get("openapi"))):
        raise ValueError("OpenAPI 3.x document required")
    paths = document.get("paths", {})
    components = document.get("components", {})
    if not isinstance(paths, dict) or not isinstance(components, dict):
        raise ValueError("invalid OpenAPI sections")
    for path, item in sorted(paths.items()):
        if not isinstance(path, str) or not path.startswith("/") or not isinstance(item, dict):
            raise ValueError("invalid OpenAPI path")
        pointer = path.replace("~", "~0").replace("/", "~1")
        for method in sorted(HTTP_METHODS.intersection(item)):
            operation = item[method]
            if not isinstance(operation, dict) or not isinstance(operation.get("responses"), dict):
                raise ValueError("invalid OpenAPI operation")
            data = ({"path_parameters": item["parameters"], **operation}
                    if "parameters" in item else operation)
            title = f"{method.upper()} {path}"
            yield Section(f"#/paths/{pointer}/{method}", title, yaml.safe_dump(data, sort_keys=False))
    schemas = components.get("schemas", {})
    if not isinstance(schemas, dict):
        raise ValueError("invalid OpenAPI schemas")
    for name, schema in sorted(schemas.items()):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", name) or not isinstance(schema, dict):
            raise ValueError("invalid OpenAPI schema")
        yield Section(f"#/components/schemas/{name}", name, yaml.safe_dump(schema, sort_keys=False))
