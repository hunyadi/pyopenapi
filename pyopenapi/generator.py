"""
Generate an OpenAPI specification from a Python class definition.

Copyright 2021-2026, Levente Hunyadi

:see: https://github.com/hunyadi/pyopenapi
"""

import dataclasses
import hashlib
import ipaddress
import operator
import typing
from collections.abc import Callable
from dataclasses import dataclass
from functools import reduce
from http import HTTPStatus
from typing import Any

from strong_typing.core import JsonType, Schema
from strong_typing.docstring import Docstring, SupportsDoc, parse_type
from strong_typing.inspection import is_type_optional, is_type_union, unwrap_optional_type, unwrap_union_types
from strong_typing.name import python_type_to_name
from strong_typing.schema import JsonSchemaGenerator, SchemaOptions, get_schema_identifier, register_schema
from strong_typing.serialization import json_dump_string, object_to_json

from .operations import EndpointOperation, HTTPMethod, get_endpoint_events, get_endpoint_operations
from .options import HTTPStatusCode, Options
from .specification import (
    Components,
    Document,
    Example,
    ExampleRef,
    MediaType,
    Operation,
    Parameter,
    ParameterLocation,
    PathItem,
    RequestBody,
    Response,
    ResponseRef,
    SchemaRef,
    Tag,
    TagGroup,
)

register_schema(
    ipaddress.IPv4Address,
    schema={
        "type": "string",
        "format": "ipv4",
        "title": "IPv4 address",
        "description": "IPv4 address, according to dotted-quad ABNF syntax as defined in RFC 2673, section 3.2.",
    },
    examples=["192.0.2.0", "198.51.100.1", "203.0.113.255"],
)

register_schema(
    ipaddress.IPv6Address,
    schema={
        "type": "string",
        "format": "ipv6",
        "title": "IPv6 address",
        "description": "IPv6 address, as defined in RFC 2373, section 2.2.",
    },
    examples=[
        "FEDC:BA98:7654:3210:FEDC:BA98:7654:3210",  # spellchecker: disable-line
        "1080:0:0:0:8:800:200C:417A",
        "1080::8:800:200C:417A",
        "FF01::101",
        "::1",
    ],
)


def http_status_to_string(status_code: HTTPStatusCode) -> str:
    "Converts an HTTP status code to a string."

    match status_code:
        case HTTPStatus():
            return str(status_code.value)
        case int():
            return str(status_code)
        case str():
            return status_code


class SchemaBuilder:
    schema_generator: JsonSchemaGenerator
    schemas: dict[str, Schema]

    def __init__(self, schema_generator: JsonSchemaGenerator) -> None:
        self.schema_generator = schema_generator
        self.schemas = {}

    def classdef_to_schema(self, typ: type[Any]) -> Schema:
        """
        Converts a type to a JSON schema.

        For nested types found in the type hierarchy, adds the type to the schema registry in the OpenAPI specification section `components`.
        """

        type_schema, type_definitions = self.schema_generator.classdef_to_schema(typ)

        # append schema to list of known schemas, to be used in OpenAPI's Components Object section
        for ref, schema in type_definitions.items():
            self._add_ref(ref, schema)

        return type_schema

    def classdef_to_named_schema(self, name: str, typ: type[Any]) -> None:
        schema = self.classdef_to_schema(typ)
        self._add_ref(name, schema)

    def classdef_to_ref(self, typ: type[Any]) -> Schema | SchemaRef:
        """
        Converts a type to a JSON schema, and if possible, returns a schema reference.

        For composite types (such as classes), adds the type to the schema registry in the OpenAPI specification section `components`.
        """

        type_schema = self.classdef_to_schema(typ)
        if typ is str or typ is int or typ is float:
            # represent simple types as themselves
            return type_schema

        type_name = get_schema_identifier(typ)
        if type_name is not None:
            return self._build_ref(type_name, type_schema)

        try:
            type_name = python_type_to_name(typ)
            return self._build_ref(type_name, type_schema)
        except TypeError:
            pass

        return type_schema

    def _build_ref(self, type_name: str, type_schema: Schema) -> SchemaRef:
        self._add_ref(type_name, type_schema)
        return SchemaRef(type_name)

    def _add_ref(self, type_name: str, type_schema: Schema) -> None:
        if type_name not in self.schemas:
            self.schemas[type_name] = type_schema


class ContentBuilder:
    schema_builder: SchemaBuilder
    schema_transformer: Callable[[Schema | SchemaRef], Schema | SchemaRef] | None
    sample_transformer: Callable[[JsonType], JsonType] | None

    def __init__(
        self,
        schema_builder: SchemaBuilder,
        schema_transformer: Callable[[Schema | SchemaRef], Schema | SchemaRef] | None = None,
        sample_transformer: Callable[[JsonType], JsonType] | None = None,
    ) -> None:
        self.schema_builder = schema_builder
        self.schema_transformer = schema_transformer
        self.sample_transformer = sample_transformer

    def build_content(self, payload_type: type[Any], examples: list[Any] | None = None) -> dict[str, MediaType]:
        "Creates the content subtree for a request or response."

        if typing.get_origin(payload_type) is list:
            media_type = "application/jsonl"
            (item_type,) = typing.get_args(payload_type)  # unpack single tuple element
        else:
            media_type = "application/json"
            item_type = payload_type

        return {media_type: self.build_media_type(item_type, examples)}

    def build_media_type(self, item_type: type[Any], examples: list[Any] | None = None) -> MediaType:
        schema = self.schema_builder.classdef_to_ref(item_type)
        if self.schema_transformer:
            schema_transformer: Callable[[Schema | SchemaRef], Schema | SchemaRef] = self.schema_transformer
            schema = schema_transformer(schema)

        if not examples:
            return MediaType(schema=schema)

        if len(examples) == 1:
            return MediaType(schema=schema, example=self._build_example(examples[0]))

        return MediaType(
            schema=schema,
            examples=self._build_examples(examples),
        )

    def _build_examples(self, examples: list[Any]) -> dict[str, Example | ExampleRef]:
        "Creates a set of several examples for a media type."

        builder = ExampleBuilder(self.sample_transformer)

        results: dict[str, Example | ExampleRef] = {}
        for example in examples:
            name, value = builder.get_named(example)
            results[name] = Example(value=value)

        return results

    def _build_example(self, example: Any) -> Any:
        "Creates a single example for a media type."

        builder = ExampleBuilder(self.sample_transformer)
        return builder.get_anonymous(example)


class ExampleBuilder:
    sample_transformer: Callable[[JsonType], JsonType]

    def __init__(
        self,
        sample_transformer: Callable[[JsonType], JsonType] | None = None,
    ) -> None:
        if sample_transformer:
            self.sample_transformer = sample_transformer
        else:
            self.sample_transformer = lambda sample: sample

    def _get_value(self, example: Any) -> JsonType:
        return self.sample_transformer(object_to_json(example))

    def get_anonymous(self, example: Any) -> JsonType:
        return self._get_value(example)

    def get_named(self, example: Any) -> tuple[str, JsonType]:
        value = self._get_value(example)

        name: str | None = None

        if type(example).__str__ is not object.__str__:  # type: ignore[comparison-overlap]
            friendly_name = str(example)
            if friendly_name.isprintable():
                name = friendly_name

        if name is None:
            hash_string = hashlib.md5(json_dump_string(value).encode("utf-8")).digest().hex()
            name = f"ex-{hash_string}"

        return name, value


@dataclass
class ResponseOptions:
    """
    Configuration options for building a response for an operation.

    :param type_descriptions: Maps each response type to a textual description (if available).
    :param examples: A list of response examples.
    :param status_catalog: Maps each response type to an HTTP status code.
    :param default_status_code: HTTP status code assigned to responses that have no mapping.
    """

    type_descriptions: dict[type[Any], str]
    examples: list[Any] | None
    status_catalog: dict[type, HTTPStatusCode]
    default_status_code: HTTPStatusCode


@dataclass
class StatusResponse:
    status_code: str
    types: list[type[Any]] = dataclasses.field(default_factory=list[type[Any]])
    examples: list[Any] = dataclasses.field(default_factory=list[Any])


class ResponseBuilder:
    content_builder: ContentBuilder

    def __init__(self, content_builder: ContentBuilder) -> None:
        self.content_builder = content_builder

    def _get_status_responses(self, options: ResponseOptions) -> dict[str, StatusResponse]:
        status_responses: dict[str, StatusResponse] = {}

        for response_type in options.type_descriptions.keys():
            status_code = http_status_to_string(options.status_catalog.get(response_type, options.default_status_code))

            # look up response for status code
            if status_code not in status_responses:
                status_responses[status_code] = StatusResponse(status_code)
            status_response = status_responses[status_code]

            # append response types that are assigned the given status code
            status_response.types.append(response_type)

            # append examples that have the matching response type
            if options.examples:
                status_response.examples.extend(example for example in options.examples if isinstance(example, response_type))

        return dict(sorted(status_responses.items()))

    def build_response(self, options: ResponseOptions) -> dict[str, Response | ResponseRef]:
        """
        Groups responses that have the same status code.
        """

        responses: dict[str, Response | ResponseRef] = {}
        status_responses = self._get_status_responses(options)
        for status_code, status_response in status_responses.items():
            response_types = tuple(status_response.types)
            composite_response_type: type[Any] | None
            if len(response_types) > 0:
                composite_response_type = reduce(operator.or_, response_types)  # pyright: ignore[reportUnknownArgumentType,reportUnknownMemberType]
            else:
                composite_response_type = None

            description = " **OR** ".join(
                filter(
                    None,
                    (options.type_descriptions[response_type] for response_type in response_types),
                )
            )

            responses[status_code] = self._build_response(
                response_type=composite_response_type,
                description=description,
                examples=status_response.examples or None,
            )

        return responses

    def _build_response(
        self,
        response_type: type[Any] | None,
        description: str,
        examples: list[Any] | None = None,
    ) -> Response:
        "Creates a response subtree."

        if response_type is not None:
            return Response(
                description=description,
                content=self.content_builder.build_content(response_type, examples),
            )
        else:
            return Response(description=description)


def schema_error_wrapper(schema: Schema | SchemaRef) -> Schema:
    "Wraps an error output schema into a top-level error schema."

    return {
        "type": "object",
        "properties": {
            "error": schema,  # type: ignore
        },
        "additionalProperties": False,
        "required": [
            "error",
        ],
    }


def sample_error_wrapper(error: JsonType) -> JsonType:
    "Wraps an error output sample into a top-level error sample."

    return {"error": error}


class Generator:
    endpoint: type[Any]
    options: Options
    schema_builder: SchemaBuilder
    responses: dict[str, Response]

    def __init__(self, endpoint: type[Any], options: Options) -> None:
        self.endpoint = endpoint
        self.options = options
        schema_generator = JsonSchemaGenerator(
            SchemaOptions(
                definitions_path="#/components/schemas/",
                use_examples=self.options.use_examples,
                property_description_fun=options.property_description_fun,
            )
        )
        self.schema_builder = SchemaBuilder(schema_generator)
        self.responses = {}

    def _build_operation(self, op: EndpointOperation) -> Operation:
        doc_string = parse_type(op.func_ref)
        doc_params = {param.name: param.description for param in doc_string.params.values()}

        # parameters passed in URL component path
        path_parameters = [
            Parameter(
                name=param_name,
                in_=ParameterLocation.Path,
                description=doc_params.get(param_name),
                required=True,
                schema=self.schema_builder.classdef_to_ref(param_type),
            )
            for param_name, param_type in op.path_params
        ]

        # parameters passed in URL component query string
        query_parameters: list[Parameter] = []
        for param_name, param_type in op.query_params:
            if is_type_optional(param_type):
                inner_type: type[Any] = typing.cast(type[Any], unwrap_optional_type(param_type))
                required = False
            else:
                inner_type = param_type
                required = True

            query_parameter = Parameter(
                name=param_name,
                in_=ParameterLocation.Query,
                description=doc_params.get(param_name),
                required=required,
                schema=self.schema_builder.classdef_to_ref(inner_type),
            )
            query_parameters.append(query_parameter)

        # parameters passed anywhere
        parameters = path_parameters + query_parameters

        # data passed in payload
        if op.request_param:
            builder = ContentBuilder(self.schema_builder)
            request_name, request_type = op.request_param
            requestBody = RequestBody(
                content={"application/json": builder.build_media_type(request_type, op.request_examples)},
                description=doc_params.get(request_name),
                required=True,
            )
        else:
            requestBody = None

        # success response types
        if doc_string.returns is None and is_type_union(op.response_type):
            # split union of return types into a list of response types
            success_type_docstring: dict[type[Any], Docstring] = {
                typing.cast(type[Any], item): parse_type(typing.cast(SupportsDoc, item)) for item in unwrap_union_types(op.response_type)
            }
            success_type_descriptions = {
                item: doc_string.short_description for item, doc_string in success_type_docstring.items() if doc_string.short_description
            }
        else:
            # use return type as a single response type
            success_type_descriptions = {op.response_type: (doc_string.returns.description if doc_string.returns else "OK")}

        response_examples = op.response_examples or []
        success_examples = [example for example in response_examples if not isinstance(example, Exception)]

        content_builder = ContentBuilder(self.schema_builder)
        response_builder = ResponseBuilder(content_builder)
        response_options = ResponseOptions(
            success_type_descriptions,
            success_examples if self.options.use_examples else None,
            self.options.success_responses,
            "200",
        )
        responses = response_builder.build_response(response_options)

        # failure response types
        if doc_string.raises:
            exception_types: dict[type, str] = {item.raise_type: item.description for item in doc_string.raises.values()}
            exception_examples = [example for example in response_examples if isinstance(example, Exception)]

            if self.options.error_wrapper:
                schema_transformer = schema_error_wrapper
                sample_transformer = sample_error_wrapper
            else:
                schema_transformer = None
                sample_transformer = None

            content_builder = ContentBuilder(
                self.schema_builder,
                schema_transformer=schema_transformer,
                sample_transformer=sample_transformer,
            )
            response_builder = ResponseBuilder(content_builder)
            response_options = ResponseOptions(
                exception_types,
                exception_examples if self.options.use_examples else None,
                self.options.error_responses,
                "500",
            )
            responses.update(response_builder.build_response(response_options))

        if op.event_type is not None:
            builder = ContentBuilder(self.schema_builder)
            callbacks = {
                f"{op.func_name}_callback": {
                    "{$request.query.callback}": PathItem(
                        post=Operation(
                            requestBody=RequestBody(content=builder.build_content(op.event_type)),
                            responses={"200": Response(description="OK")},
                        )
                    )
                }
            }

        else:
            callbacks = None

        return Operation(
            tags=[op.defining_class.__name__],
            summary=doc_string.short_description,
            description=doc_string.long_description,
            parameters=parameters,
            requestBody=requestBody,
            responses=responses,
            callbacks=callbacks,
            deprecated=op.deprecated,
            security=[] if op.public else None,
        )

    def _build_extra_type_groups(self, extra_types: dict[str, list[type[Any]]]) -> dict[str, list[str]]:
        """
        Creates a dictionary of group captions as keys, and schema names as values.

        :param extra_types: A dictionary of type categories and list of types in that category.
        """

        extra_groups: dict[str, list[str]] = {}

        for category_name, category_items in extra_types.items():
            refs: list[str] = []

            for extra_type in category_items:
                name = python_type_to_name(extra_type)
                self.schema_builder.classdef_to_named_schema(name, extra_type)
                refs.append(name)

            if refs:
                extra_groups[category_name] = refs

        return extra_groups

    def generate(self) -> Document:
        paths: dict[str, PathItem] = {}
        endpoint_classes: set[type[Any]] = set()
        for op in get_endpoint_operations(self.endpoint, use_examples=self.options.use_examples):
            endpoint_classes.add(op.defining_class)

            operation = self._build_operation(op)

            if op.http_method is HTTPMethod.GET:
                pathItem = PathItem(get=operation)
            elif op.http_method is HTTPMethod.PUT:
                pathItem = PathItem(put=operation)
            elif op.http_method is HTTPMethod.POST:
                pathItem = PathItem(post=operation)
            elif op.http_method is HTTPMethod.DELETE:
                pathItem = PathItem(delete=operation)
            elif op.http_method is HTTPMethod.PATCH:
                pathItem = PathItem(patch=operation)
            else:
                raise NotImplementedError(f"unknown HTTP method: {op.http_method}")

            route = op.get_route()
            if route in paths:
                paths[route].update(pathItem)
            else:
                paths[route] = pathItem

        operation_tags: list[Tag] = []
        for cls in endpoint_classes:
            doc_string = parse_type(cls)  # type: ignore[arg-type]
            operation_tags.append(
                Tag(
                    name=cls.__name__,
                    description=doc_string.long_description,
                    displayName=doc_string.short_description,
                )
            )

        # types that are produced/consumed by operations
        schema_refs = list(self.schema_builder.schemas.keys())

        # types that are emitted by events
        event_refs: list[str] = []
        events = get_endpoint_events(self.endpoint)
        for name, event_type in events.items():
            self.schema_builder.classdef_to_named_schema(name, event_type)
            event_refs.append(name)

        # types that are explicitly declared
        extra_type_groups: dict[str, list[str]] = {}
        if self.options.extra_types is not None:
            match self.options.extra_types:
                case list():
                    extra_type_groups = self._build_extra_type_groups({"AdditionalTypes": self.options.extra_types})
                case dict():
                    extra_type_groups = self._build_extra_type_groups(self.options.extra_types)

        # sub-group for schemas, events and additional types
        type_groups: dict[str, list[str]] = {}
        if schema_refs:
            type_groups["Schemas"] = schema_refs
        if event_refs:
            type_groups["Events"] = event_refs
        type_groups.update(extra_type_groups)

        # top-level tag groups
        tags = list(operation_tags)
        tag_groups: list[TagGroup] = []
        if operation_tags:
            tag_groups.append(
                TagGroup(
                    name=self.options.map("Operations"),
                    tags=sorted(tag.name for tag in operation_tags),
                )
            )
        if type_groups:
            group_names: list[str] = []
            for group_name, member_names in type_groups.items():
                group_names.append(group_name)
                for name in member_names:
                    schema = self.schema_builder.schemas[name]
                    schema_tags = typing.cast(list[str], schema.setdefault("x-tags", []))
                    if group_name not in schema_tags:
                        schema_tags.append(group_name)
                displayName = self.options.map(group_name)
                if group_name != displayName:
                    tag = Tag(name=group_name, displayName=displayName)
                else:
                    tag = Tag(name=group_name)
                tags.append(tag)
            tag_groups.append(
                TagGroup(
                    name=self.options.map("Types"),
                    tags=group_names,
                )
            )

        # assign a default security scheme
        if self.options.default_security_scheme:
            securitySchemes = {"Default": self.options.default_security_scheme}
        else:
            securitySchemes = None

        # ensure that schemas always have a short identifiable name that appears in the navigation sidebar
        schema_list: list[tuple[str, Schema]] = []
        for name, schema in self.schema_builder.schemas.items():
            title: str | None = typing.cast(str | None, schema.get("title"))
            description: str | None = typing.cast(str | None, schema.get("description"))
            if title is not None:
                if description is None:
                    schema["description"] = title
                else:
                    schema["description"] = f"{title}\n\n{description}"
            schema["title"] = name
            schema_list.append((name, schema))
        schema_list.sort()

        return Document(
            openapi=".".join(str(item) for item in self.options.version),
            info=self.options.info,
            jsonSchemaDialect=("https://json-schema.org/draft/2020-12/schema" if self.options.version >= (3, 1, 0) else None),
            servers=[self.options.server],
            paths=paths,
            components=Components(
                schemas=dict(schema_list),
                responses=self.responses,
                securitySchemes=securitySchemes,
            ),
            security=[{"Default": []}],
            tags=tags,
            tagGroups=tag_groups,
        )
