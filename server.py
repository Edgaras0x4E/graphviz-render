import asyncio
import base64
import os
import secrets
import signal
from asyncio.subprocess import PIPE
from http import HTTPStatus
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

COMMAND = '/opt/graphviz/bin/dot'
CHUNK = 65536
ENVIRONMENT = {'PATH': '/usr/bin', 'SERVER_NAME': 'graphviz-render'}
MEDIA_TYPES = {'png': 'image/png', 'svg': 'image/svg+xml'}
SVG_HEADERS = {
    'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    'X-Content-Type-Options': 'nosniff',
}
HEADER_SAFE = ''.join(chr(code) for code in range(0x20, 0x7f) if chr(code) != '%')
API_KEY = os.environ.get('API_KEY', '')
REQUEST_LIMIT = int(os.environ.get('REQUEST_LIMIT', 1024 * 1024))
TIME_LIMIT = float(os.environ.get('TIME_LIMIT', 10))
OUTPUT_LIMIT = int(os.environ.get('OUTPUT_LIMIT', 5 * 1024 * 1024))
MESSAGE_LIMIT = int(os.environ.get('MESSAGE_LIMIT', 10_000))
HEADER_LIMIT = int(os.environ.get('HEADER_LIMIT', 2048))
PROCESS_LIMIT = int(os.environ.get('PROCESS_LIMIT', 4))
PROCESSES = asyncio.Semaphore(PROCESS_LIMIT)

Engine = Literal['circo', 'dot', 'fdp', 'neato', 'nop', 'nop1', 'nop2', 'osage', 'patchwork', 'sfdp', 'twopi']
Format = Literal['png', 'svg']


class Refused(Exception):

    def __init__(self, code, message=''):
        super().__init__(code)
        self.code = code
        self.message = message


class RenderRequest(BaseModel):
    dot: Annotated[str, Field(description='The Graphviz DOT text.')]
    engine: Annotated[Engine, Field(description='The Graphviz layout engine.')] = 'dot'
    format: Annotated[Format, Field(description='The output format.')] = 'png'
    raw: Annotated[bool, Field(description='true returns the image file as the response body.')] = False


class Rendering(BaseModel):
    output: Annotated[str, Field(description='The PNG or SVG file, base64-encoded.')]
    warnings: Annotated[str, Field(description='What Graphviz wrote to standard error, or an empty string.')]


class Refusal(BaseModel):
    error: Annotated[str, Field(description='request, graphviz, time, size or memory.')]
    message: Annotated[str, Field(description='The Graphviz error message for graphviz, otherwise empty.')]


def stop(process):
    if process.returncode is None:
        process.kill()


async def feed(stream, data):
    try:
        stream.write(data)
        await stream.drain()
        stream.close()
        await stream.wait_closed()
    except (BrokenPipeError, ConnectionResetError):
        pass


async def read_output(stream, process):
    data = bytearray()
    while chunk := await stream.read(CHUNK):
        data += chunk
        if len(data) > OUTPUT_LIMIT:
            stop(process)
            return None
    return bytes(data)


async def read_messages(stream):
    data = bytearray()
    while chunk := await stream.read(CHUNK):
        data += chunk[:MESSAGE_LIMIT - len(data)]
    return bytes(data)


async def render(source, engine, output_format):
    process = await asyncio.create_subprocess_exec(
        COMMAND, f'-K{engine}', f'-T{output_format}', stdin=PIPE, stdout=PIPE, stderr=PIPE, env=ENVIRONMENT,
    )
    try:
        async with asyncio.timeout(TIME_LIMIT):
            output, messages, _sent = await asyncio.gather(
                read_output(process.stdout, process), read_messages(process.stderr), feed(process.stdin, source.encode()),
            )
            await process.wait()
    except TimeoutError:
        raise Refused('time') from None
    finally:
        stop(process)
        await process.wait()
    if output is None:
        raise Refused('size')
    if process.returncode == -signal.SIGKILL:
        raise Refused('memory')
    text = messages.decode('utf-8', 'replace').strip()
    if process.returncode:
        raise Refused('graphviz', text)
    return output, text


def header_value(text):
    value = ''
    for character in text:
        part = quote(character, safe=HEADER_SAFE)
        if len(value) + len(part) > HEADER_LIMIT:
            break
        value += part
    return value.rstrip(' ')


def refusal(code, message=''):
    return JSONResponse({'error': code, 'message': message}, status_code=400 if code == 'request' else 422)


async def authorize(key: Annotated[str | None, Security(APIKeyHeader(name='X-API-Key', auto_error=False))]):
    if API_KEY and not (key and secrets.compare_digest(key.encode(), API_KEY.encode())):
        raise HTTPException(401)


app = FastAPI(
    title='graphviz-render', summary='Renders Graphviz DOT text as PNG or SVG.', max_body_size=REQUEST_LIMIT,
)


@app.exception_handler(Refused)
async def refused(request, exc):
    return refusal(exc.code, exc.message)


@app.exception_handler(RequestValidationError)
async def invalid(request, exc):
    return refusal('request')


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    code = HTTPStatus(exc.status_code).phrase.lower().replace(' ', '_')
    return JSONResponse({'error': code}, status_code=exc.status_code, headers=exc.headers)


@app.get('/health')
async def health() -> dict[str, str]:
    return {'status': 'ok'}


@app.post(
    '/render', response_model=Rendering, dependencies=[Depends(authorize)],
    responses={
        200: {'content': {'image/png': {}, 'image/svg+xml': {}}}, 400: {'model': Refusal}, 422: {'model': Refusal},
    },
)
async def post_render(body: RenderRequest):
    async with PROCESSES:
        output, warnings = await render(body.dot, body.engine, body.format)
    if body.raw:
        headers = dict(SVG_HEADERS) if body.format == 'svg' else {}
        value = header_value(warnings)
        if value:
            headers['X-Graphviz-Warnings'] = value
        return Response(output, media_type=MEDIA_TYPES[body.format], headers=headers)
    return Rendering(output=base64.b64encode(output).decode('ascii'), warnings=warnings)
