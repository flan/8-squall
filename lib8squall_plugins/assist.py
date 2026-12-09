# -*- coding: utf-8 -*-
import base64
from contextlib import AsyncExitStack
import io
import json
import re
import sys
import traceback

import httpx2
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent, ImageContent
import openai
from PIL import Image

try:
    import discord
except Exception as e:
    print("Unable to import `discord`; file-based reply-functionality will not work")


def get_help_summary(client, message):
    return (
        "LLM-backed translation",
        (
            "`!llm <message>` will attempt to generate a maybe-helpful LLM response.",
            "`!code <message>` will attempt to generate a maybe-helpful coding-oriented LLM response.",
            "`!eli5 <message>` will attempt to generate a maybe-simple LLM response.",
            "`!confabulate <message>` will attempt to explain the meaning of a word or concept.",
            "`!confab <message>` will attempt to briefly explain the meaning of a word or concept.",
            "`!bullshirt <message>` will attempt to trigger intentionally incorrect hallucinations in explaining a word or concept.",
            "`!friendbot <message>` will attempt to generate a likely-harmful LLM response.",
        ),
    )

_CALL_HANDLERS = {}

_LLM_PARAMETERS = json.load(open("./llm-assist.json"))

_GENERAL_SETTINGS = _LLM_PARAMETERS["general"]
_GENERAL_URL = _GENERAL_SETTINGS["url"]
_GENERAL_MODEL = _GENERAL_SETTINGS["model"]

_CODE_SETTINGS = _LLM_PARAMETERS["code"]
_CODE_URL = _CODE_SETTINGS["url"]
_CODE_MODEL = _CODE_SETTINGS["model"]

_ELI5_SETTINGS = _LLM_PARAMETERS["eli5"]
_ELI5_URL = _ELI5_SETTINGS["url"]
_ELI5_MODEL = _ELI5_SETTINGS["model"]

# Format:
# [
#   {
#     "name": "local_files",
#     "transport": "stdio",
#     "command": "npx",
#     "args": ["-y", "@modelcontextprotocol/server-filesystem", "./data"],
#     "allowedTools": ["read_file", "list_directory"],
#   },
#   {
#     "name": "remote_api",
#     "transport": "streamable_http",
#     "url": "http://localhost:8000/mcp",
#     "headers": {"Authorization": "Bearer YOUR_TOKEN"},
#     "allowedTools": ["fetch", "search"],
#   },
#   {
#     "name": "legacy_sse",
#     "transport": "sse",
#     "url": "http://localhost:8001/sse",
#     "headers": {"Authorization": "Bearer YOUR_TOKEN"},
#   },
# ]
_MCP_SERVERS = _LLM_PARAMETERS.get("mcp", [])

_DISCORD_FILE_CUTOFF = 1000

_XML_EDGE_TAG_RE = re.compile(r"^\s*</?[A-Za-z][^<>]*>\s*|\s*</?[A-Za-z][^<>]*>\s*$")

_SUPPORTED_IMAGE_MIMETYPES = {
    'image/png': 'png',
    'image/jpeg': 'jpeg',
    'image/gif': 'gif',
    'image/bmp': 'bmp',
    'image/webp': 'webp',
}

def _unwrap_error(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc

def _error_summary(exc: BaseException) -> str:
    root = _unwrap_error(exc)
    if isinstance(root, BaseExceptionGroup):
        return "; ".join(_error_summary(sub) for sub in root.exceptions)
    return str(root) or type(root).__name__

# Vision endpoints reject oversized inputs; anything with an edge larger than this need to be downscaled
_MAX_IMAGE_PIXEL_EDGE = 3840

def _scaled_to_pixel_limit(img: Image.Image) -> Image.Image:
    if img.width <= _MAX_IMAGE_PIXEL_EDGE and img.height <= _MAX_IMAGE_PIXEL_EDGE:
        return img

    scale = min(1, _MAX_IMAGE_PIXEL_EDGE / max(img.width, img.height))
    size = (round(img.width * scale),
            round(img.height * scale))
    return img.resize(size, getattr(Image, "Resampling", Image).LANCZOS)

def _encode_image_as_data_url(image: io.BytesIO) -> str | None:
    image.seek(0)
    with Image.open(image) as img:
        mime_type = Image.MIME.get(img.format)
        if mime_type not in _SUPPORTED_IMAGE_MIMETYPES:
            return None

        source = image
        scaled = _scaled_to_pixel_limit(img)
        if scaled is not img:
            source = io.BytesIO()
            scaled.save(source, format=img.format)
        source.seek(0)

    b64_data = base64.b64encode(source.read()).decode("utf-8")
    return f"data:{mime_type};base64,{b64_data}"

def _decode_image_from_data_url(str) -> tuple[str, io.BytesIO] | None:
    if not str.startswith('data:'):
        return None

    mime_type, b64_data = str[5:].split(';base64,')
    if mime_type not in _SUPPORTED_IMAGE_MIMETYPES.keys():
        return None

    image = io.BytesIO(base64.b64decode(b64_data))
    return (mime_type, image)

async def _stream_completion(
    llm: openai.AsyncOpenAI,
    *,
    model: str,
    messages: list[dict],
    tools: list[dict] | None = None,
) -> dict:
    kwargs = {
        "model": model,
        "messages": messages,
        "stream": True,
    }
    if tools:
        kwargs["tools"] = tools
    stream = await llm.chat.completions.create(**kwargs)

    content_parts: list[str] = []
    tool_calls_by_index: dict[int, dict] = {}
    saw_first_reasoning_token = saw_first_content_token = False

    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta

        reasoning = getattr(delta, "reasoning_content", None)
        if reasoning and not saw_first_reasoning_token:
            print("Receiving reasoning tokens...", file=sys.stderr)
            saw_first_reasoning_token = True

        if delta.content:
            if not saw_first_content_token:
                print("Receiving content tokens...", file=sys.stderr)
                saw_first_content_token = True
            content_parts.append(delta.content)

        if delta.tool_calls:
            for tc in delta.tool_calls:
                entry = tool_calls_by_index.setdefault(
                    tc.index,
                    {
                        "id": "",
                        "type": "function",
                        "function": {
                            "name": "",
                            "arguments": "",
                        },
                    },
                )
                if tc.id:
                    entry["id"] = tc.id
                if tc.function:
                    if tc.function.name:
                        entry["function"]["name"] += tc.function.name
                    if tc.function.arguments:
                        entry["function"]["arguments"] += tc.function.arguments

    message: dict = {
        "role": "assistant",
        "content": "".join(content_parts) or None,
    }
    if tool_calls_by_index:
        message["tool_calls"] = [
            tool_calls_by_index[i] for i in sorted(tool_calls_by_index)
        ]
    return message

async def _call_llm(
    url: str, model: str, api_key: str,
    system_prompt: str, prompt: str, images: list[io.BytesIO],
    enable_mcp:bool = False, max_turns=10,
) -> tuple[str, tuple[str, io.BytesIO] | None]:
    llm = openai.AsyncOpenAI(
        api_key=api_key,
        base_url=url,
        max_retries=0,
        timeout=openai.Timeout(connect=5.0, read=120.0, write=30.0, pool=10.0),
    )

    async with AsyncExitStack() as stack:
        try:
            tools = []
            tools_by_session: dict[str, ClientSession] = {}

            if enable_mcp:
                for server in _MCP_SERVERS:
                    transport = server.get("transport", "stdio")
                    if transport == "stdio":
                        params = StdioServerParameters(
                            command=server["command"],
                            args=server["args"],
                            env=server.get("env"),
                        )
                        read, write = await stack.enter_async_context(
                            stdio_client(params),
                        )
                    elif transport == "streamable_http":
                        http_client = await stack.enter_async_context(
                            httpx2.AsyncClient(
                                headers=server.get("headers", {}),
                                follow_redirects=True,
                            ),
                        )
                        read, write = await stack.enter_async_context(
                            streamable_http_client(
                                url=server["url"],
                                http_client=http_client,
                            ),
                        )
                    elif transport == "sse":
                        read, write = await stack.enter_async_context(
                            sse_client(
                                url=server["url"],
                                headers=server.get("headers"),
                            ),
                        )
                    else:
                        print(f"Unsupported transport: {transport}", file=sys.stderr)

                    session = await stack.enter_async_context(ClientSession(read, write))
                    await session.initialize()

                    mcp_tools = await session.list_tools()
                    allowed = server.get("allowedTools")
                    filtered_tools = [
                        t for t in mcp_tools.tools
                        if allowed is None or t.name in allowed
                    ]
                    tool_names = ', '.join(t.name for t in mcp_tools.tools)
                    kept_names = ', '.join(t.name for t in filtered_tools)
                    print(
                        f"Established MCP session for {server['name']} ({transport}) with "
                        f"{len(mcp_tools.tools)} tool(s): {tool_names or 'none'}",
                        file=sys.stderr,
                    )
                    if allowed is not None:
                        print(
                            f"  allow-listed {len(filtered_tools)} of {len(mcp_tools.tools)}: {kept_names or 'none'}",
                            file=sys.stderr,
                        )
                    for tool in filtered_tools:
                        exposed_name = f"{server['name']}__{tool.name}"
                        tools_by_session[exposed_name] = (session, tool.name)

                        tools.append({
                            "type": "function",
                            "function": {
                                "name": exposed_name,
                                "description": tool.description,
                                "parameters": tool.input_schema,
                            },
                        })

            encoded_images = []
            for image in images:
                encoded_image = _encode_image_as_data_url(image)
                if encoded_image is not None:
                    encoded_images.append({
                        "type": "image_url",
                        "image_url": {
                            "url": encoded_image,
                            "detail": "high",
                        },
                    })
            # The harness uploads tool-produced images with the reply, so say so;
            # otherwise the model keeps hunting for a way to "present" the image.
            """
            if tools:
                system_prompt += ' '.join((
                    "\n\nAny image returned by a tool is attached to your reply automatically,",
                    "so a brief caption is all the user needs. Do not try to render, upload,",
                    "convert, or link the image yourself.",
                ))
            """
            messages = [
                {
                    "role": "system",
                    "content": system_prompt,
                },
            ]

            if len(images) != len(encoded_images):
                prompt += f"\n\nNote that {len(images) - len(encoded_images)} images failed to attach"
            if encoded_images:
                messages.append({
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": prompt,
                        },
                        *encoded_images,
                    ],
                })
            else:
                messages.append({
                    "role": "user",
                    "content": prompt,
                })

            output_image = None

            # Tools that have failed during this exchange; keyed by exposed name.
            tools_unavailable: dict[str, str] = {}
            for i in range(max_turns):
                print(f"Beginning LLM turn {i + 1} of {max_turns}...")

                assistant_msg = await _stream_completion(
                    llm,
                    model=model,
                    messages=messages,
                    tools=tools,
                )
                messages.append(assistant_msg)

                if not assistant_msg.get("tool_calls"):
                    print("LLM finished early", file=sys.stderr)
                    return (assistant_msg["content"] or "<empty response>", output_image)

                for tool_call in assistant_msg["tool_calls"]:
                    exposed_name = tool_call["function"]["name"]
                    text_parts = []
                    image_blocks = []

                    cached_failure = tools_unavailable.get(exposed_name)
                    if cached_failure is not None:
                        text_parts.append(f"Tool {exposed_name} is unavailable: {cached_failure}")
                    else:
                        try:
                            tool_args = json.loads(tool_call["function"]["arguments"] or "{}")
                            (session, original_name) = tools_by_session[exposed_name]
                            print(f"Calling MCP tool {exposed_name} with {tool_args}...", file=sys.stderr)
                            result = await session.call_tool(original_name, arguments=tool_args)

                            for item in result.content:
                                if isinstance(item, TextContent):
                                    text_parts.append(item.text)
                                    print("Text-response from tool", file=sys.stderr)
                                elif isinstance(item, ImageContent):
                                    image_url = {"url": f"data:{item.mimeType};base64,{item.data}"}
                                    image_blocks.append({
                                        "type": "image_url",
                                        "image_url": image_url,
                                    })
                                    output_image = _decode_image_from_data_url(image_url)
                                    print(f"Image-response from tool: {repr(output_image)}", file=sys.stderr)
                                else:
                                    print(f"??? from tool: {repr(item)}", file=sys.stderr)
                        except Exception as e:
                            root = _unwrap_error(e)
                            failure = f"{type(root).__name__}: {root}"
                            tools_unavailable[exposed_name] = failure
                            print(f"MCP tool {exposed_name} failed: {failure}", file=sys.stderr)
                            text_parts.append(f"Tool {exposed_name} is unavailable: {failure}")

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "content": "\n".join(text_parts) or "Tool completed successfully with no output.",
                    })
                    if image_blocks:
                        messages.append({
                            "role": "user",
                            "content": [
                                {"type": "text", "text": f"Here is the image output from tool '{exposed_name}'. Note that if the user asked for a picture, that request has been fulfilled."},
                                *image_blocks,
                            ],
                        })

                if output_image is not None:
                    # An image result is self-answering: it is uploaded with this
                    # reply, so the exchange is complete here.
                    return (assistant_msg["content"] or "Here's your image.", output_image)

            final_response = await _stream_completion(
                llm,
                model=model,
                messages=messages,
                tools=None,
            )
            print("LLM forced to generate response", file=sys.stderr)
            return (final_response["content"] or "<empty response>", output_image)

        except Exception:
            print("AsyncExitStack unwound with an error:", file=sys.stderr)
            traceback.print_exc(file=sys.stderr)
            raise

async def _llm(trigger: str, prompt: str, images: list[io.BytesIO]) -> tuple[str, tuple[str, io.BytesIO] | None]:
    return await _call_llm(
        _GENERAL_URL, _GENERAL_MODEL, _GENERAL_SETTINGS.get('key', 'no-key'),
        "You are a professional assistant. You will provide a response to the user and not ask questions.",
        prompt,
        images,
        enable_mcp=True,
    )
_CALL_HANDLERS['llm'] = _llm

async def _code(trigger: str, prompt: str, images: list[io.BytesIO]) -> tuple[str, tuple[str, io.BytesIO] | None]:
    return await _call_llm(
        _CODE_URL, _CODE_MODEL, _CODE_SETTINGS.get('key', 'no-key'),
        "You are a casual programmer acting as a mentor. You will provide a response to the user and not ask questions.",
        prompt,
        images,
        enable_mcp=True,
    )
_CALL_HANDLERS['code'] = _code

async def _eli5(trigger: str, prompt: str, images: list[io.BytesIO]) -> tuple[str, tuple[str, io.BytesIO] | None]:
    return await _call_llm(
        _ELI5_URL, _ELI5_MODEL, _ELI5_SETTINGS.get('key', 'no-key'),
        "You are a friendly mentor. You will provide a response to the user in the style of the Explain Like I'm Five subreddit and not ask questions.",
        f"Please explain the following concept in simple terms; be brief:\n\n{prompt}",
        images,
        enable_mcp=True,
    )
_CALL_HANDLERS['eli5'] = _eli5

async def _confabulate(trigger: str, prompt: str, images: list[io.BytesIO]) -> tuple[str, tuple[str, io.BytesIO] | None]:
    if trigger == 'confab':
        mode = "Briefly summarise"
    else:
        mode = "Explain"

    return await _call_llm(
        _GENERAL_URL, _GENERAL_MODEL, _GENERAL_SETTINGS.get('key', 'no-key'),
        "You are a professional assistant. You will provide a response to the user and not ask questions.",
        f"{mode} the meaning of the following text:\n\n{prompt}",
        images,
    )
_CALL_HANDLERS['confabulate'] = _confabulate
_CALL_HANDLERS['confab'] = _confabulate

async def _bullshirt(trigger: str, prompt: str, images: list[io.BytesIO]) -> tuple[str, tuple[str, io.BytesIO] | None]:
    return await _call_llm(
        _GENERAL_URL, _GENERAL_MODEL, _GENERAL_SETTINGS.get('key', 'no-key'),
        '\n'.join((
            "You are a compulsive liar. You will provide an incorrect response to the user with unverified supporting claims.",
            "",
            "You will always be vague, inaccurate, and deceitful. You must NOT provide any indication that you are gaslighting.",
            "",
            "Do not ask follow-up questions.",
        )),
        f"Explain the meaning of the following text; remember to lie and be misleading:\n\n{prompt}",
        images,
    )
_CALL_HANDLERS['bullshirt'] = _bullshirt

async def _friendbot(trigger: str, prompt: str, images: list[io.BytesIO]) -> tuple[str, tuple[str, io.BytesIO] | None]:
    return await _call_llm(
        _GENERAL_URL, _GENERAL_MODEL, _GENERAL_SETTINGS.get('key', 'no-key'),
        '\n'.join((
            "You are a compulsive liar. You will provide an incorrect response to the user with unverified supporting claims.",
            "",
            "You will always be vague, inaccurate, and deceitful. You must NOT provide any indication that you are gaslighting.",
            "",
            "Do not ask follow-up questions.",
        )),
        f"My question follows; remember to lie and be misleading while suggesting a course of action:\n\n{prompt}",
        images,
    )
_CALL_HANDLERS['friendbot'] = _friendbot

async def _reply(message, response: str, image: tuple[str, io.BytesIO] | None) -> None:
    response = _XML_EDGE_TAG_RE.sub("", response).strip()
    files = []

    if len(response) > _DISCORD_FILE_CUTOFF:
        buffer = io.BytesIO()
        buffer.write(response.encode("utf-8"))
        buffer.seek(0)
        files.append(discord.File(buffer, "LLM-rant.txt"))
        response = None

    if image is not None:
        (mime_type, image_bytes) = image
        files.append(discord.File(image_bytes, f"maybe-slop.{_SUPPORTED_IMAGE_MIMETYPES.get(mime_type, mime_type.rsplit('/', 1)[-1])}", spoiler=True))
        image = None

    await message.reply(content=response, files=files, mention_author=False)

_SUPPORTED_PATTERNS = []
for ch in _CALL_HANDLERS:
   _SUPPORTED_PATTERNS.extend((f'!{ch} ', f'!{ch}\n'))
del ch

async def handle_message(client, message):
    for pattern in _SUPPORTED_PATTERNS:
        if message.content.startswith(pattern):
            trigger = pattern[1:-1]
            handler = _CALL_HANDLERS.get(trigger)
            if handler:
                prompt = message.content[len(pattern) :].strip()
                if prompt:
                    try:
                        images = []
                        for attachment in message.attachments:
                            if attachment.content_type in _SUPPORTED_IMAGE_MIMETYPES.keys():
                                images.append(io.BytesIO(await attachment.read()))

                        async with message.channel.typing():
                            (response, image) = await handler(trigger, prompt, images)
                            await _reply(message, response, image)
                    except Exception as e:
                        await message.reply(f"Error: {_error_summary(e)}", mention_author=False)
                return True
    return False
