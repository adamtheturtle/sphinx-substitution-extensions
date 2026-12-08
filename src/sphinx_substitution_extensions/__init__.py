"""Custom Sphinx extensions."""

from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import InitVar, dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    ClassVar,
    Literal,
    Protocol,
    TypeAlias,
    TypeGuard,
    runtime_checkable,
)
from unittest.mock import patch

from beartype import beartype
from beartype.door import TypeHint
from docutils.nodes import (
    Element,
    Node,
    Text,
    TextElement,
    document,
    reference,
    substitution_definition,
    system_message,
)
from docutils.nodes import target as target_node
from docutils.parsers.rst import directives
from docutils.parsers.rst.directives.images import Image
from docutils.parsers.rst.directives.misc import Include as DocutilsInclude
from docutils.parsers.rst.roles import code_role
from docutils.parsers.rst.states import Inliner, RSTState
from docutils.statemachine import StringList
from myst_parser.mdit_to_docutils.base import DocutilsRenderer
from myst_parser.mocking import MockInliner, MockState
from sphinx import addnodes
from sphinx.application import Sphinx
from sphinx.config import Config
from sphinx.directives.code import CodeBlock, LiteralInclude
from sphinx.directives.other import Include
from sphinx.environment import BuildEnvironment
from sphinx.errors import SphinxError
from sphinx.roles import XRefRole
from sphinx.util.typing import ExtensionMetadata
from typing_extensions import TypeAliasType, override

from sphinx_substitution_extensions.shared import (
    CONTENT_SUBSTITUTION_OPTION_NAME,
    NO_CONTENT_SUBSTITUTION_OPTION_NAME,
    NO_PATH_SUBSTITUTION_OPTION_NAME,
    NO_SUBSTITUTION_OPTION_NAME,
    PATH_SUBSTITUTION_OPTION_NAME,
    SUBSTITUTION_OPTION_NAME,
)

# Keep the legacy static alias to preserve complete type information.
if TYPE_CHECKING:
    SubstitutionValue: TypeAlias = (
        str
        | int
        | float
        | list["SubstitutionValue"]
        | dict[str, "SubstitutionValue"]
    )
else:
    SubstitutionValue = TypeAliasType(
        "SubstitutionValue",
        str
        | int
        | float
        | list["SubstitutionValue"]
        | dict[str, "SubstitutionValue"],
    )
Substitutions: TypeAlias = dict[str, SubstitutionValue]

# Avoid Any-valued converter results until our minimum Sphinx includes
# https://github.com/sphinx-doc/sphinx/pull/14672.
OptionSpec: TypeAlias = dict[str, Callable[[str], object]]


def _is_list_or_tuple(
    value: object, /
) -> TypeGuard[list[object] | tuple[object, ...]]:
    """Identify the containers that can hold MyST delimiters."""
    return isinstance(value, (list, tuple))


@dataclass(frozen=True, kw_only=True)
class _Delimiters:
    """Opening and closing markers for a substitution."""

    opening: str
    closing: str


@dataclass(frozen=True, kw_only=True)
class _MystSubstitutions:
    """Document-local settings for MyST substitutions."""

    delimiters: _Delimiters
    enable_extensions: Collection[str]
    substitutions: Mapping[str, SubstitutionValue]


@beartype
def _delimiter_pair(*, value: object) -> _Delimiters:
    """Return a validated pair of string delimiters."""
    assert _is_list_or_tuple(value)
    delimiters = value
    opening = delimiters[0]
    assert isinstance(opening, str)
    closing = delimiters[1]
    assert isinstance(closing, str)
    assert delimiters[2:] == delimiters[:0]
    return _Delimiters(opening=opening, closing=closing)


@beartype
def _get_myst_config(
    *, context: Inliner | MockInliner | MockState | RSTState
) -> _MystSubstitutions | None:
    """Get the effective MyST configuration from a parsing context."""
    if isinstance(context, (MockInliner, MockState)):
        # MyST merges front matter into a document-local configuration before
        # it creates these parsing contexts. The Sphinx configuration only
        # contains the global ``conf.py`` values.
        # https://github.com/executablebooks/MyST-Parser/issues/680 tracks
        # substitutions inside directives, but its proposed PR registers them
        # only after directives have run:
        # https://github.com/executablebooks/MyST-Parser/pull/966
        renderer: object = vars(context)["_renderer"]
        assert isinstance(renderer, DocutilsRenderer)
        config = renderer.md_config
        return _MystSubstitutions(
            delimiters=_delimiter_pair(value=config.sub_delimiters),
            enable_extensions=config.enable_extensions,
            substitutions=config.substitutions,
        )

    return None


@beartype
def _validate_substitution_key(*, key: str) -> None:
    """Validate that a substitution key does not contain dots.

    Dots are reserved for nested access notation in flattened keys
    (e.g., |a.b.c| for nested dictionaries or |items.0| for lists).
    Allowing dots in user-defined keys would create ambiguity between
    a literal key name and a path to a nested value.

    A :class:`~sphinx.errors.SphinxError` is raised if the key contains a dot.
    """
    if "." in key:
        message = (
            f"Substitution key {key!r} contains a dot ('.'). "
            "Dots are reserved for nested access notation "
            "(e.g., |a.b.c| for nested dictionaries or |items.0| for lists)."
        )
        raise SphinxError(message)


@beartype
def _flatten_substitutions(
    *,
    substitutions: Substitutions,
) -> dict[str, str]:
    """Flatten nested substitutions dictionary using dot notation.

    Recursively processes nested dictionaries and lists, converting them
    to a flat dictionary where keys represent the path to each value using
    dot notation. For example::

        {'a': {'b': {'c': 'value'}}} -> {'a.b.c': 'value'}
        {'items': [{'name': 'a'}]} -> {'items.0.name': 'a'}

    A :class:`~sphinx.errors.SphinxError` is raised if any key in the nested
    structure contains a dot.
    """
    result: dict[str, str] = {}
    stack: list[tuple[str, SubstitutionValue]] = [("", substitutions)]

    while len(stack) > 0:
        current_key, current_value = stack.pop()

        match current_value:
            case dict():
                for key, value in current_value.items():
                    _validate_substitution_key(key=key)
                    new_key = (
                        f"{current_key}.{key}" if current_key != "" else key
                    )
                    stack.append((new_key, value))
            case list():
                for idx, item in enumerate(iterable=current_value):
                    new_key = (
                        f"{current_key}.{idx}"
                        if current_key != ""
                        else str(object=idx)
                    )
                    stack.append((new_key, item))
            case _:
                result[current_key] = str(object=current_value)

    return result


def _is_source_suffix_mapping(
    value: object, /
) -> TypeGuard[Mapping[str, str]]:
    """Identify Sphinx's normalized mapping of suffixes to file types."""
    return TypeHint(hint=Mapping[str, str]).is_bearable(obj=value)


def _markdown_suffixes(*, config: Config) -> set[str]:
    """Find the filename suffixes that Sphinx treats as Markdown."""
    source_suffixes: object = config["source_suffix"]
    assert _is_source_suffix_mapping(source_suffixes)
    return {
        key.lstrip(".")
        for key, value in source_suffixes.items()
        if value == "markdown"
    }


def _is_extension_collection(value: object, /) -> TypeGuard[Collection[str]]:
    """Identify the configured MyST extension names."""
    return TypeHint(hint=Collection[str]).is_bearable(obj=value)


def _is_substitution_mapping(
    value: object, /
) -> TypeGuard[Mapping[str, SubstitutionValue]]:
    """Identify a MyST mapping of substitution names to supported
    values.
    """
    return TypeHint(hint=Mapping[str, SubstitutionValue]).is_bearable(
        obj=value
    )


@beartype
def _get_delimiter_pairs(
    *,
    env: BuildEnvironment,
    config: Config,
    myst_config: _MystSubstitutions | None,
) -> set[_Delimiters]:
    """Get the delimiter pairs for substitution."""
    markdown_suffixes = _markdown_suffixes(config=config)

    # Use `| |` on reST as it is the default substitution syntax.
    # Use `| |` on MyST for backwards compatibility as this is what we
    # originally shipped with.
    delimiter_pairs = {_Delimiters(opening="|", closing="|")}
    parser_supported_formats = set(env.parser.supported)
    if len(parser_supported_formats.intersection(markdown_suffixes)) > 0:
        if myst_config is None:
            configured_delimiters: object = config["myst_sub_delimiters"]
            delimiters = _delimiter_pair(value=configured_delimiters)
        else:
            delimiters = myst_config.delimiters
        delimiter_pairs.add(
            _Delimiters(
                opening=delimiters.opening * 2, closing=delimiters.closing * 2
            )
        )

    return delimiter_pairs


@beartype
def _get_substitution_defs(
    *,
    env: BuildEnvironment,
    config: Config,
    substitution_defs: dict[str, substitution_definition],
    myst_config: _MystSubstitutions | None,
) -> dict[str, str]:
    """Get the substitution definitions from the environment."""
    markdown_suffixes = _markdown_suffixes(config=config)

    parser_supported_formats = set(env.parser.supported)
    if len(parser_supported_formats.intersection(markdown_suffixes)) > 0:
        if myst_config is None:
            configured_extensions: object = config["myst_enable_extensions"]
            configured_substitutions: object = config["myst_substitutions"]
            assert _is_extension_collection(configured_extensions)
            assert _is_substitution_mapping(configured_substitutions)
            enable_extensions = configured_extensions
            substitutions = dict(configured_substitutions)
        else:
            enable_extensions = myst_config.enable_extensions
            substitutions = dict(myst_config.substitutions)

        if "substitution" in enable_extensions:
            return _flatten_substitutions(
                substitutions=substitutions,
            )
    else:
        return {
            key: value.astext() for key, value in substitution_defs.items()
        }

    return {}


@beartype
def _apply_substitutions(
    *,
    text: str,
    substitution_defs: dict[str, str],
    delimiter_pairs: set[_Delimiters],
) -> str:
    """Apply substitutions to text using the given delimiter pairs."""
    new_text = text
    for name, replacement in substitution_defs.items():
        for delimiter_pair in delimiter_pairs:
            new_text = new_text.replace(
                f"{delimiter_pair.opening}{name}{delimiter_pair.closing}",
                replacement,
            )
    return new_text


@beartype
def _should_apply_substitutions(
    *,
    options: Collection[str],
    config: Config,
    yes_flag: str,
    no_flag: str,
) -> bool:
    """
    Whether substitutions should be applied based on flags and
    configuration.
    """
    if no_flag in options:
        return False
    if yes_flag in options:
        return True
    enabled: object = config["substitutions_default_enabled"]
    return bool(enabled)


@beartype
def _process_node(
    *,
    node: Element,
    source_path: Path | None,
    substitution_defs: dict[str, str],
    delimiter_pairs: set[_Delimiters],
) -> None:
    """Recursively process nodes to apply substitutions."""
    if (
        source_path is not None
        and node.source is not None
        and Path(node.source).resolve() != source_path
    ):
        return

    node.rawsource = _apply_substitutions(
        text=node.rawsource,
        substitution_defs=substitution_defs,
        delimiter_pairs=delimiter_pairs,
    )

    for child in list(node.children):
        if isinstance(child, Text):
            node.replace(
                old=child,
                new=Text(
                    data=_apply_substitutions(
                        text=child.astext(),
                        substitution_defs=substitution_defs,
                        delimiter_pairs=delimiter_pairs,
                    ),
                ),
            )
        else:
            assert isinstance(child, Element)
            _process_node(
                node=child,
                source_path=source_path,
                substitution_defs=substitution_defs,
                delimiter_pairs=delimiter_pairs,
            )


@beartype
def _substitute_hyperlink_targets(
    app: Sphinx,
    doctree: document,
    /,
) -> None:
    """Replace placeholders in hyperlink targets."""
    enabled: object = app.config["substitutions_hyperlink_targets_enabled"]
    if not bool(enabled):
        return

    substitution_defs = _get_substitution_defs(
        env=app.env,
        config=app.config,
        substitution_defs=doctree.substitution_defs,
        myst_config=None,
    )
    delimiter_pairs = _get_delimiter_pairs(
        env=app.env,
        config=app.config,
        myst_config=None,
    )

    for node in doctree.findall():
        if not isinstance(node, (reference, target_node)):
            continue

        refuri = node.attributes.get("refuri")
        if isinstance(refuri, str):
            node["refuri"] = _apply_substitutions(
                text=refuri,
                substitution_defs=substitution_defs,
                delimiter_pairs=delimiter_pairs,
            )


@beartype
class SubstitutionCodeBlock(CodeBlock):
    """Similar to CodeBlock but replaces placeholders with variables."""

    @override
    def run(self) -> list[Node]:
        """Replace placeholders with given variables."""
        new_content = StringList()
        existing_content = self.content
        myst_config = _get_myst_config(context=self.state)
        substitution_defs = _get_substitution_defs(
            env=self.env,
            config=self.config,
            substitution_defs=self.state.document.substitution_defs,
            myst_config=myst_config,
        )

        delimiter_pairs = _get_delimiter_pairs(
            env=self.env,
            config=self.config,
            myst_config=myst_config,
        )

        should_apply_substitutions = _should_apply_substitutions(
            options=self.options,
            config=self.config,
            yes_flag=SUBSTITUTION_OPTION_NAME,
            no_flag=NO_SUBSTITUTION_OPTION_NAME,
        )

        for item in existing_content:
            new_item = item
            if should_apply_substitutions:
                new_item = _apply_substitutions(
                    text=item,
                    substitution_defs=substitution_defs,
                    delimiter_pairs=delimiter_pairs,
                )
            new_item_string_list = StringList(initlist=[new_item])
            new_content.extend(other=new_item_string_list)

        self.content = new_content
        return super().run()


# Preserve the inherited attribute type while giving this directive its own
# option dictionary.
SubstitutionCodeBlock.option_spec = {
    **OptionSpec(CodeBlock.option_spec),
    SUBSTITUTION_OPTION_NAME: directives.flag,
    NO_SUBSTITUTION_OPTION_NAME: directives.flag,
}


@dataclass(frozen=True, kw_only=True)
class _RoleResult:
    """Nodes and messages produced by a markup role."""

    nodes: list[Node]
    messages: list[system_message]

    def __iter__(self) -> Iterator[list[Node] | list[system_message]]:
        """Provide nodes and messages in the order the parser unpacks."""
        yield self.nodes
        yield self.messages


@beartype
class SubstitutionCodeRole:
    """Custom role for substitution code."""

    options: ClassVar[dict[str, object]] = {
        "class": directives.class_option,
        "language": directives.unchanged,
    }

    # Vulture reports this method as unused when self is positional-only.
    # https://github.com/jendrikseipp/vulture/pull/444
    def __call__(  # noqa: V103
        self,
        typ: str,
        rawtext: str,
        text: str,
        lineno: int,
        inliner: Inliner | MockInliner,
        /,
        *,
        options: dict[str, object] | None = None,
        content: list[str] | None = None,
    ) -> _RoleResult:
        """Replace placeholders with given variables."""
        settings = inliner.document.settings
        env: object = vars(settings)["env"]
        assert isinstance(env, BuildEnvironment)
        myst_config = _get_myst_config(context=inliner)
        substitution_defs = _get_substitution_defs(
            env=env,
            config=env.config,
            substitution_defs=inliner.document.substitution_defs,
            myst_config=myst_config,
        )

        delimiter_pairs = _get_delimiter_pairs(
            env=env,
            config=env.config,
            myst_config=myst_config,
        )

        text = _apply_substitutions(
            text=text,
            substitution_defs=substitution_defs,
            delimiter_pairs=delimiter_pairs,
        )
        rawtext = _apply_substitutions(
            text=rawtext,
            substitution_defs=substitution_defs,
            delimiter_pairs=delimiter_pairs,
        )

        # ``types-docutils`` says that ``code_role`` requires an ``Inliner``
        # for ``inliner``.
        #
        # We can remove this when
        # https://github.com/executablebooks/MyST-Parser/issues/1017
        # is resolved by typing ``inliner`` as ``Inliner``.
        if isinstance(inliner, MockInliner):
            new_inliner = Inliner()
            new_inliner.document = inliner.document
            inliner = new_inliner

        nodes, messages = code_role(
            typ,
            rawtext=rawtext,
            text=text,
            lineno=lineno,
            inliner=inliner,
            options={} if options is None else options,
            content=[] if content is None else content,
        )
        return _RoleResult(nodes=nodes, messages=messages)


@beartype
class SubstitutionLiteralInclude(LiteralInclude):
    """
    Similar to LiteralInclude but replaces placeholders with
    variables.
    """

    @override
    def run(self) -> list[Node]:
        """
        Replace placeholders with given variables in the file path
        and/or
        included file content.
        """
        myst_config = _get_myst_config(context=self.state)
        should_apply_path_substitutions = _should_apply_substitutions(
            options=self.options,
            config=self.config,
            yes_flag=PATH_SUBSTITUTION_OPTION_NAME,
            no_flag=NO_PATH_SUBSTITUTION_OPTION_NAME,
        )

        if should_apply_path_substitutions:
            substitution_defs = _get_substitution_defs(
                env=self.env,
                config=self.config,
                substitution_defs=self.state.document.substitution_defs,
                myst_config=myst_config,
            )

            delimiter_pairs = _get_delimiter_pairs(
                env=self.env,
                config=self.config,
                myst_config=myst_config,
            )

            for argument_index, argument in enumerate(iterable=self.arguments):
                self.arguments[argument_index] = _apply_substitutions(
                    text=argument,
                    substitution_defs=substitution_defs,
                    delimiter_pairs=delimiter_pairs,
                )

        nodes_list = super().run()

        should_apply_content_substitutions = _should_apply_substitutions(
            options=self.options,
            config=self.config,
            yes_flag=CONTENT_SUBSTITUTION_OPTION_NAME,
            no_flag=NO_CONTENT_SUBSTITUTION_OPTION_NAME,
        )

        if should_apply_content_substitutions:
            substitution_defs = _get_substitution_defs(
                env=self.env,
                config=self.config,
                substitution_defs=self.state.document.substitution_defs,
                myst_config=myst_config,
            )

            delimiter_pairs = _get_delimiter_pairs(
                env=self.env,
                config=self.config,
                myst_config=myst_config,
            )

            for node in nodes_list:
                assert isinstance(node, Element)
                _process_node(
                    node=node,
                    source_path=None,
                    substitution_defs=substitution_defs,
                    delimiter_pairs=delimiter_pairs,
                )

        return nodes_list


# Preserve the inherited attribute type while giving this directive its own
# option dictionary.
SubstitutionLiteralInclude.option_spec = {
    **OptionSpec(LiteralInclude.option_spec),
    CONTENT_SUBSTITUTION_OPTION_NAME: directives.flag,
    PATH_SUBSTITUTION_OPTION_NAME: directives.flag,
    NO_CONTENT_SUBSTITUTION_OPTION_NAME: directives.flag,
    NO_PATH_SUBSTITUTION_OPTION_NAME: directives.flag,
}


@beartype
class SubstitutionInclude(Include):
    """
    Similar to Include but replaces placeholders with variables in the
    path.
    """

    option_spec: ClassVar[OptionSpec | None] = {
        **(Include.option_spec if Include.option_spec is not None else {}),
        CONTENT_SUBSTITUTION_OPTION_NAME: directives.flag,
        PATH_SUBSTITUTION_OPTION_NAME: directives.flag,
        NO_CONTENT_SUBSTITUTION_OPTION_NAME: directives.flag,
        NO_PATH_SUBSTITUTION_OPTION_NAME: directives.flag,
    }

    def _run_with_include_read(
        self,
        *,
        env: BuildEnvironment,
        substitution_defs: dict[str, str],
        delimiter_pairs: set[_Delimiters],
    ) -> list[Node]:
        """Apply substitutions after existing include-read listeners."""
        include_read_emitted = False
        _relative_path, absolute_path = env.relfn2path(
            filename=self.arguments[0],
        )
        current_include_path = Path(absolute_path).resolve()

        def substitute_include_content(
            _app: Sphinx,
            relative_path: Path,
            _parent_docname: str,
            content: list[str],
            /,
        ) -> None:
            """Substitute content changed by earlier listeners."""
            included_path = (env.srcdir / relative_path).resolve()
            if included_path != current_include_path:
                return

            nonlocal include_read_emitted
            include_read_emitted = True
            content[0] = _apply_substitutions(
                text=content[0],
                substitution_defs=substitution_defs,
                delimiter_pairs=delimiter_pairs,
            )

        listener_id = env.events.connect(
            name="include-read",
            callback=substitute_include_content,
            priority=999,
        )
        try:
            nodes_list = list(super().run())
        finally:
            env.events.disconnect(listener_id=listener_id)

        if not include_read_emitted:
            for node in nodes_list:
                assert isinstance(node, Element)
                _process_node(
                    node=node,
                    source_path=current_include_path,
                    substitution_defs=substitution_defs,
                    delimiter_pairs=delimiter_pairs,
                )

        return nodes_list

    @override
    def run(self) -> list[Node]:
        """Replace placeholders in the path and/or included content."""
        env: object = vars(self.state.document.settings)["env"]

        if env is None:
            return list(DocutilsInclude.run(self=self))
        assert isinstance(env, BuildEnvironment)

        config: Config = env.config
        myst_config = _get_myst_config(context=self.state)
        should_apply_path_substitutions = _should_apply_substitutions(
            options=self.options,
            config=config,
            yes_flag=PATH_SUBSTITUTION_OPTION_NAME,
            no_flag=NO_PATH_SUBSTITUTION_OPTION_NAME,
        )
        should_apply_content_substitutions = _should_apply_substitutions(
            options=self.options,
            config=config,
            yes_flag=CONTENT_SUBSTITUTION_OPTION_NAME,
            no_flag=NO_CONTENT_SUBSTITUTION_OPTION_NAME,
        )

        if not (
            should_apply_path_substitutions
            or should_apply_content_substitutions
        ):
            return list(super().run())

        substitution_defs = _get_substitution_defs(
            env=env,
            config=config,
            substitution_defs=self.state.document.substitution_defs,
            myst_config=myst_config,
        )
        delimiter_pairs = _get_delimiter_pairs(
            env=env,
            config=config,
            myst_config=myst_config,
        )

        if should_apply_path_substitutions:
            for argument_index, argument in enumerate(iterable=self.arguments):
                argument_text: str = argument
                self.arguments[argument_index] = _apply_substitutions(
                    text=argument_text,
                    substitution_defs=substitution_defs,
                    delimiter_pairs=delimiter_pairs,
                )

        if not should_apply_content_substitutions:
            return list(super().run())

        if "include-read" in env.events.listeners:
            return self._run_with_include_read(
                env=env,
                substitution_defs=substitution_defs,
                delimiter_pairs=delimiter_pairs,
            )

        original_insert_input = self.state_machine.insert_input

        def insert_substituted_input(
            input_lines: list[str],
            source: str,
            /,
        ) -> None:
            """Insert included lines after applying substitutions."""
            substituted_lines = [
                _apply_substitutions(
                    text=line,
                    substitution_defs=substitution_defs,
                    delimiter_pairs=delimiter_pairs,
                )
                for line in input_lines
            ]
            original_insert_input(
                input_lines=substituted_lines,
                source=source,
            )

        # ``Include.run`` only queues these lines.  Nested includes are parsed
        # after it returns, when this patch has already been removed.
        with patch.object(
            target=self.state_machine,
            attribute="insert_input",
            new=insert_substituted_input,
        ):
            nodes_list = list(super().run())

        for node in nodes_list:
            assert isinstance(node, Element)
            _process_node(
                node=node,
                source_path=None,
                substitution_defs=substitution_defs,
                delimiter_pairs=delimiter_pairs,
            )

        return nodes_list


@beartype
class SubstitutionImage(Image):
    """
    Similar to Image but replaces placeholders with variables in the
    path.
    """

    option_spec: ClassVar[OptionSpec | None] = {
        **(Image.option_spec if Image.option_spec is not None else {}),
        PATH_SUBSTITUTION_OPTION_NAME: directives.flag,
        NO_PATH_SUBSTITUTION_OPTION_NAME: directives.flag,
    }

    @override
    def run(self) -> list[Node]:
        """Replace placeholders with given variables in the image path."""
        env: object = vars(self.state.document.settings)["env"]
        assert isinstance(env, BuildEnvironment)
        config: Config = env.config
        myst_config = _get_myst_config(context=self.state)

        should_apply_path_substitutions = _should_apply_substitutions(
            options=self.options,
            config=config,
            yes_flag=PATH_SUBSTITUTION_OPTION_NAME,
            no_flag=NO_PATH_SUBSTITUTION_OPTION_NAME,
        )

        if should_apply_path_substitutions:
            substitution_defs = _get_substitution_defs(
                env=env,
                config=config,
                substitution_defs=self.state.document.substitution_defs,
                myst_config=myst_config,
            )

            delimiter_pairs = _get_delimiter_pairs(
                env=env,
                config=config,
                myst_config=myst_config,
            )

            for argument_index, argument in enumerate(iterable=self.arguments):
                argument_text: str = argument
                self.arguments[argument_index] = _apply_substitutions(
                    text=argument_text,
                    substitution_defs=substitution_defs,
                    delimiter_pairs=delimiter_pairs,
                )

        return list(super().run())


@beartype
@dataclass(frozen=True, eq=False, repr=False)
class SubstitutionXRefRole:
    """Apply substitutions to the title and target of a download role."""

    fix_parens: InitVar[bool] = False
    lowercase: InitVar[bool] = False
    nodeclass: InitVar[type[Element] | None] = None
    innernodeclass: InitVar[type[TextElement] | None] = None
    warn_dangling: InitVar[bool] = False
    options: dict[str, object] = field(init=False, default_factory=dict)
    """Role options extended by Docutils during registration."""

    _role: XRefRole = field(init=False)

    def __post_init__(
        self,
        fix_parens: bool,
        lowercase: bool,
        nodeclass: type[Element] | None,
        innernodeclass: type[TextElement] | None,
        warn_dangling: bool,
    ) -> None:
        """Configure the underlying Sphinx reference role."""
        object.__setattr__(
            self,
            "_role",
            XRefRole(
                fix_parens=fix_parens,
                lowercase=lowercase,
                nodeclass=nodeclass,
                innernodeclass=innernodeclass,
                warn_dangling=warn_dangling,
            ),
        )

    # Vulture reports this method as unused when self is positional-only.
    # https://github.com/jendrikseipp/vulture/pull/444
    def __call__(  # noqa: V103
        self,
        name: str,
        rawtext: str,
        text: str,
        lineno: int,
        inliner: Inliner | MockInliner,
        /,
        *,
        options: dict[str, object] | None = None,
        content: list[str] | None = None,
    ) -> _RoleResult:
        """Build a reference and substitute its title and target."""
        if isinstance(inliner, Inliner):
            sphinx_inliner = inliner
        else:
            # The Sphinx role uses MyST's MockInliner at runtime.
            sphinx_inliner = Inliner()
            sphinx_inliner.document = inliner.document
            sphinx_inliner.reporter = inliner.reporter
        nodes, messages = self._role(
            name=name,
            rawtext=rawtext,
            text=text,
            lineno=lineno,
            inliner=sphinx_inliner,
            options=options,
            content=[] if content is None else content,
        )
        for node in nodes:
            if isinstance(node, self._role.nodeclass) and "reftarget" in node:
                self._substitute(node=node, inliner=inliner)
        return _RoleResult(nodes=nodes, messages=messages)

    def _substitute(
        self,
        *,
        node: Element,
        inliner: Inliner | MockInliner,
    ) -> None:
        """Replace the label and target using document substitutions."""
        env = self._role.env
        myst_config = _get_myst_config(context=inliner)
        substitution_defs = _get_substitution_defs(
            env=env,
            config=env.config,
            substitution_defs=inliner.document.substitution_defs,
            myst_config=myst_config,
        )
        delimiter_pairs = _get_delimiter_pairs(
            env=env,
            config=env.config,
            myst_config=myst_config,
        )
        title = self._role.title
        target = self._role.target
        if self._role.lowercase:
            target = target.lower()
        if self._role.fix_parens:
            title, target = self._role.update_title_and_target(
                title=title, target=target
            )
        title = _apply_substitutions(
            text=title,
            substitution_defs=substitution_defs,
            delimiter_pairs=delimiter_pairs,
        )
        target = _apply_substitutions(
            text=target,
            substitution_defs=substitution_defs,
            delimiter_pairs=delimiter_pairs,
        )
        title, target = self._role.process_link(
            env=env,
            refnode=node,
            has_explicit_title=self._role.has_explicit_title,
            title=title,
            target=target,
        )
        node["reftarget"] = target
        label = node[0]
        assert isinstance(label, Element)
        label["classes"] = [
            class_name.removeprefix("substitution-")
            for class_name in self._role.classes
        ]
        label.children = []
        label += Text(data=title)


@runtime_checkable
class _ConfigRegistrar(Protocol):
    """Sphinx's configuration registration interface for this
    extension.
    """

    def add_config_value(
        self, *, name: str, default: object, rebuild: Literal["html"]
    ) -> None:
        """Register a configuration value that requires an HTML
        rebuild.
        """
        raise NotImplementedError(name, default, rebuild)


def _register_config(*, app: _ConfigRegistrar) -> None:
    """Register the extension's configuration values."""
    app.add_config_value(name="substitutions", default=[], rebuild="html")
    app.add_config_value(
        name="substitutions_hyperlink_targets_enabled",
        default=False,
        rebuild="html",
    )
    app.add_config_value(
        name="substitutions_default_enabled",
        default=False,
        rebuild="html",
    )


@beartype
def setup(app: Sphinx, /) -> ExtensionMetadata:
    """Add the custom directives to Sphinx."""
    _register_config(app=app)
    directives.register_directive(
        name="code-block",
        directive=SubstitutionCodeBlock,
    )
    directives.register_directive(
        name="literalinclude",
        directive=SubstitutionLiteralInclude,
    )
    directives.register_directive(
        name="include",
        directive=SubstitutionInclude,
    )
    directives.register_directive(
        name="image",
        directive=SubstitutionImage,
    )
    app.add_role(name="substitution-code", role=SubstitutionCodeRole())
    substitution_download_role = SubstitutionXRefRole(
        nodeclass=addnodes.download_reference,
    )
    app.add_role(name="substitution-download", role=substitution_download_role)
    _ = app.connect(
        event="doctree-read",
        callback=_substitute_hyperlink_targets,
    )
    return {
        "parallel_read_safe": True,
        "version": version(distribution_name="sphinx-substitution-extensions"),
    }
