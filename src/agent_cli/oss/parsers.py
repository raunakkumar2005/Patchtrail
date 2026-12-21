import re
from dataclasses import dataclass
from pathlib import Path


SKIPPED_DIRECTORIES = {
    ".git",
    ".hg",
    ".svn",
    ".agent",
    ".venv",
    "build",
    "dist",
    "node_modules",
    "vendor",
    "venv",
}
MAX_SOURCE_BYTES = 1_000_000


@dataclass(frozen=True)
class ParsedSymbol:
    name: str
    kind: str
    line: int


def parse_symbols(path: Path) -> tuple[list[ParsedSymbol], list[str]]:
    if path.is_symlink():
        return [], []
    if any(part in SKIPPED_DIRECTORIES for part in path.parts):
        return [], []
    suffix = path.suffix.lower()
    if suffix not in {".py", ".js", ".jsx", ".ts", ".tsx"}:
        return [], []
    if path.name.casefold().startswith(("generated_", "generated.")):
        return [], []
    if suffix in {".js", ".jsx"} and path.name.casefold().endswith(".min.js"):
        return [], []
    try:
        source = path.read_bytes()
    except OSError:
        return [], []
    if len(source) > MAX_SOURCE_BYTES:
        return [], []
    try:
        text = source.decode("utf-8")
    except UnicodeDecodeError:
        return [], []
    if len(text.splitlines()) > 20_000:
        return [], []

    try:
        import tree_sitter
        if suffix == ".py":
            import tree_sitter_python

            language = tree_sitter.Language(tree_sitter_python.language())
        elif suffix in {".js", ".jsx"}:
            import tree_sitter_javascript

            language = tree_sitter.Language(tree_sitter_javascript.language())
        else:
            import tree_sitter_typescript

            language = tree_sitter.Language(
                (
                    tree_sitter_typescript.language_tsx()
                    if suffix == ".tsx"
                    else tree_sitter_typescript.language_typescript()
                )
            )
    except (ImportError, AttributeError):
        return [], []

    parser = tree_sitter.Parser(language)
    tree = parser.parse(source)
    root = tree.root_node
    symbols: list[ParsedSymbol] = []
    imports: list[str] = []

    def visit(node) -> None:
        node_type = node.type
        node_text = node.text.decode("utf-8", errors="replace") if node.text else ""
        if suffix == ".py":
            if node_type == "function_definition":
                name = _first_named_child_text(node, "identifier")
                if name:
                    symbols.append(
                        ParsedSymbol(name, "function", node.start_point.row + 1)
                    )
            elif node_type == "class_definition":
                name = _first_named_child_text(node, "identifier")
                if name:
                    symbols.append(
                        ParsedSymbol(name, "class", node.start_point.row + 1)
                    )
            elif node_type in {"import_statement", "import_from_statement"}:
                imports.extend(_python_imports(node_text))
        else:
            if node_type in {
                "function_declaration",
                "generator_function_declaration",
                "method_definition",
            }:
                name = _first_named_child_text(
                    node,
                    {"identifier", "property_identifier", "function_name"},
                )
                if name:
                    symbols.append(
                        ParsedSymbol(name, "function", node.start_point.row + 1)
                    )
            elif node_type in {"class_declaration", "abstract_class_declaration"}:
                name = _first_named_child_text(
                    node,
                    {"identifier", "type_identifier", "property_identifier"},
                )
                if name:
                    symbols.append(
                        ParsedSymbol(name, "class", node.start_point.row + 1)
                    )
            elif node_type in {"interface_declaration", "type_alias_declaration"}:
                name = _first_named_child_text(
                    node,
                    {"identifier", "type_identifier"},
                )
                if name:
                    symbols.append(
                        ParsedSymbol(name, "type", node.start_point.row + 1)
                    )
            elif node_type == "import_statement":
                imports.extend(_javascript_imports(node_text))

        for child in node.named_children:
            visit(child)

    visit(root)
    unique_symbols = sorted(
        set(symbols),
        key=lambda item: (item.line, item.kind, item.name),
    )
    return unique_symbols, sorted(set(imports))


def _first_named_child_text(node, types) -> str:
    wanted = {types} if isinstance(types, str) else set(types)
    for child in node.named_children:
        if child.type in wanted:
            return child.text.decode("utf-8", errors="replace")
    return ""


def _python_imports(node_text: str) -> list[str]:
    imports: list[str] = []
    for match in re.findall(r"\b(?:import|from)\s+([A-Za-z_][\w.]*)", node_text):
        imports.append(match)
    return imports


def _javascript_imports(node_text: str) -> list[str]:
    match = re.search(
        r"(?:from\s+)?[\"']([^\"']+)[\"']|require\s*\(\s*[\"']([^\"']+)",
        node_text,
    )
    if not match:
        return []
    return [match.group(1) or match.group(2)]
