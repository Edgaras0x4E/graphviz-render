import asyncio
import base64
import logging
import os
import re
import secrets
import signal
import time
from asyncio.subprocess import PIPE
from http import HTTPStatus
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

COMMAND = '/opt/graphviz/bin/dot'
KEEP_DIR = '/renders'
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
KEEP_TIME = float(os.environ.get('KEEP_TIME', 86400))
KEEP_LIMIT = int(os.environ.get('KEEP_LIMIT', 0))
IMAGE_ID = re.compile(r'[A-Za-z0-9_-]{43}')
PROCESSES = asyncio.Semaphore(PROCESS_LIMIT)
KEEPING = asyncio.Lock()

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
    keep: Annotated[bool, Field(description='true keeps the image and returns its id, when KEEP_LIMIT is more than 0.')] = False


class Rendering(BaseModel):
    output: Annotated[str, Field(description='The PNG or SVG file, base64-encoded.')]
    warnings: Annotated[str, Field(description='What Graphviz wrote to standard error, or an empty string.')]
    id: Annotated[str | None, Field(description='The id of the kept image, when keep is true and the image was kept.')] = None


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


def kept_files():
    files = []
    for path in Path(KEEP_DIR).iterdir():
        if path.suffix[1:] in MEDIA_TYPES and IMAGE_ID.fullmatch(path.stem):
            status = path.stat()
            files.append((status.st_mtime, status.st_size, path))
    return sorted(files)


def keep(output, output_format):
    if len(output) > KEEP_LIMIT:
        return None
    try:
        files = kept_files()
        total = sum(size for _modified, size, _path in files)
        now = time.time()
        for modified, size, path in files:
            if modified + KEEP_TIME > now and total + len(output) <= KEEP_LIMIT:
                break
            path.unlink(missing_ok=True)
            total -= size
        image_id = secrets.token_urlsafe(32)
        Path(KEEP_DIR, f'{image_id}.{output_format}').write_bytes(output)
    except OSError as error:
        logging.getLogger('uvicorn.error').warning('The image was not kept: %s', error)
        return None
    return image_id


def kept(image_id):
    if not IMAGE_ID.fullmatch(image_id):
        return None
    for output_format in MEDIA_TYPES:
        path = Path(KEEP_DIR, f'{image_id}.{output_format}')
        try:
            modified = path.stat().st_mtime
        except FileNotFoundError:
            continue
        if modified + KEEP_TIME <= time.time():
            path.unlink(missing_ok=True)
            return None
        return output_format, path.read_bytes()
    return None


def header_value(text):
    value = ''
    for character in text:
        part = quote(character, safe=HEADER_SAFE)
        if len(value) + len(part) > HEADER_LIMIT:
            break
        value += part
    return value.rstrip(' ')


def image_response(output, output_format, warnings=''):
    headers = dict(SVG_HEADERS) if output_format == 'svg' else {}
    value = header_value(warnings)
    if value:
        headers['X-Graphviz-Warnings'] = value
    return Response(output, media_type=MEDIA_TYPES[output_format], headers=headers)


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
    '/render', response_model=Rendering, response_model_exclude_none=True, dependencies=[Depends(authorize)],
    responses={
        200: {'content': {'image/png': {}, 'image/svg+xml': {}}}, 400: {'model': Refusal}, 422: {'model': Refusal},
    },
)
async def post_render(body: RenderRequest):
    async with PROCESSES:
        output, warnings = await render(body.dot, body.engine, body.format)
    image_id = None
    if body.keep:
        async with KEEPING:
            image_id = await asyncio.to_thread(keep, output, body.format)
    if body.raw:
        response = image_response(output, body.format, warnings)
        if image_id:
            response.headers['X-Render-Id'] = image_id
        return response
    return Rendering(output=base64.b64encode(output).decode('ascii'), warnings=warnings, id=image_id)


@app.get(
    '/renders/{image_id}', response_class=Response, dependencies=[Depends(authorize)],
    responses={200: {'content': {'image/png': {}, 'image/svg+xml': {}}}, 404: {'description': 'No kept image has this id.'}},
)
def get_render(image_id: str):
    image = kept(image_id)
    if image is None:
        raise HTTPException(404)
    return image_response(image[1], image[0])
