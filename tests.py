import asyncio
import base64
import importlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree

import httpx2
from fastapi.testclient import TestClient

import server

PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
SAMPLE = '''digraph figure2 {
  label="Figure 2: Accept order";
  labelloc=t;
  in_order [shape=point, style=invis];
  out_confirmation [shape=point, style=invis];
  p21 [shape=circle, label="2.1\\nCheck\\norder"];
  p22 [shape=circle, label="2.2\\nRecord\\norder"];
  orders [shape=plaintext, label=<<TABLE BORDER="0" CELLBORDER="1" CELLPADDING="6"><TR><TD SIDES="TB">Orders</TD></TR></TABLE>>];
  in_order -> p21 [label="order"];
  p21 -> p22 [label="valid order"];
  p22 -> orders [label="order"];
  p22 -> out_confirmation [label="order confirmation"];
}
'''
KILL_ITSELF = 'import os, signal; os.kill(os.getpid(), signal.SIGKILL)'
SLEEP = 'import time; time.sleep(5)'
PAUSE = 'import time; time.sleep(0.2)'
KEY = 'test-key'
SETTINGS = (
    'API_KEY', 'REQUEST_LIMIT', 'TIME_LIMIT', 'OUTPUT_LIMIT', 'MESSAGE_LIMIT', 'HEADER_LIMIT', 'PROCESS_LIMIT',
)


def setUpModule():
    unittest.enterModuleContext(patch.dict(os.environ))
    for name in SETTINGS:
        os.environ.pop(name, None)
    importlib.reload(server)


@contextmanager
def configured(**values):
    with patch.dict(os.environ, values):
        importlib.reload(server)
    try:
        yield
    finally:
        importlib.reload(server)


def send(method='POST', path='/render', body=b'', headers=None):
    client = TestClient(server.app, raise_server_exceptions=False)
    return client.request(method, path, content=body, headers={'content-type': 'application/json', **(headers or {})})


def call(method='POST', path='/render', body=b'', headers=None):
    response = send(method, path, body, headers)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, {'text': response.text}


def render(**payload):
    return call(body=json.dumps(payload).encode())


def output(answer):
    return base64.b64decode(answer.get('output', ''))


def root_tag(data):
    try:
        return ElementTree.fromstring(data).tag
    except ElementTree.ParseError:
        return None


def complete_graph(size):
    return 'digraph {' + ' '.join(f'n{i}->n{j};' for i in range(size) for j in range(size) if i != j) + '}'


def spawned(start=None):
    processes = []
    original = asyncio.create_subprocess_exec

    async def record(*arguments, **options):
        process = await (start or original)(*arguments, **options)
        processes.append(process)
        return process
    return processes, patch('server.asyncio.create_subprocess_exec', record)


class RoutingTests(unittest.TestCase):

    def test_health_returns_200_with_status_ok_without_the_api_key_while_one_is_set(self):
        with configured(API_KEY=KEY):
            self.assertEqual(call('GET', '/health'), (200, {'status': 'ok'}))

    def test_an_unknown_path_returns_404_with_error_not_found(self):
        self.assertEqual(call('POST', '/other'), (404, {'error': 'not_found'}))


class ApiKeyTests(unittest.TestCase):

    def test_with_an_api_key_set_a_request_without_it_or_with_a_wrong_one_returns_401_unauthorized_and_starts_no_graphviz(self):
        processes, recording = spawned()
        body = json.dumps({'dot': SAMPLE}).encode()
        cases = (('no key', {}), ('wrong key', {'X-API-Key': 'wrong'}))
        with recording, configured(API_KEY=KEY):
            for case, headers in cases:
                with self.subTest(case=case):
                    self.assertEqual(call(body=body, headers=headers), (401, {'error': 'unauthorized'}))
        self.assertEqual(processes, [])

    def test_with_an_api_key_set_a_request_with_the_key_returns_200_with_the_png(self):
        with configured(API_KEY=KEY):
            status, answer = call(body=json.dumps({'dot': SAMPLE}).encode(), headers={'X-API-Key': KEY})
        self.assertEqual((status, output(answer)[:8]), (200, PNG_SIGNATURE))


class RawTests(unittest.TestCase):

    def test_a_raw_request_returns_200_with_the_image_file_its_media_type_and_no_warnings_header(self):
        cases = (
            ('png', 'image/png', lambda data: data[:8], PNG_SIGNATURE),
            ('svg', 'image/svg+xml', root_tag, '{http://www.w3.org/2000/svg}svg'),
        )
        for output_format, media_type, read, expected in cases:
            with self.subTest(format=output_format):
                response = send(body=json.dumps({'dot': SAMPLE, 'format': output_format, 'raw': True}).encode())
                self.assertEqual(
                    (response.status_code, response.headers.get('content-type'), read(response.content),
                     response.headers.get('x-graphviz-warnings')),
                    (200, media_type, expected, None),
                )

    def test_a_raw_request_returns_the_graphviz_warnings_percent_encoded_in_x_graphviz_warnings(self):
        body = json.dumps({'dot': 'digraph { a [shape=nosuchshape]; b [shape=forma_\u0105] }', 'raw': True}).encode()
        self.assertEqual(
            send(body=body).headers.get('x-graphviz-warnings'),
            'Warning: using box for unknown shape nosuchshape%0AWarning: using box for unknown shape forma_%C4%85',
        )

    def test_a_raw_svg_response_has_the_sandbox_policy_and_nosniff_headers_and_a_raw_png_response_has_neither(self):
        policy = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        cases = (('svg', (policy, 'nosniff')), ('png', (None, None)))
        for output_format, expected in cases:
            with self.subTest(format=output_format):
                headers = send(body=json.dumps({'dot': SAMPLE, 'format': output_format, 'raw': True}).encode()).headers
                self.assertEqual(
                    (headers.get('content-security-policy'), headers.get('x-content-type-options')), expected,
                )

    def test_the_warnings_header_is_cut_at_the_header_limit_from_the_environment_not_inside_an_escape_and_with_no_space_at_the_end(self):
        body = json.dumps({'dot': 'digraph { a [shape=nosuchshape]; b [shape=forma_\u0105] }', 'raw': True}).encode()
        cases = (
            ('limit inside the escape of the line end', '50', 'Warning: using box for unknown shape nosuchshape'),
            ('limit directly after a space', '9', 'Warning:'),
        )
        for case, limit, expected in cases:
            with self.subTest(case=case), configured(HEADER_LIMIT=limit):
                self.assertEqual(send(body=body).headers.get('x-graphviz-warnings'), expected)


class RenderTests(unittest.TestCase):

    def test_a_request_with_an_engine_returns_200_and_starts_graphviz_with_that_engine(self):
        original = asyncio.create_subprocess_exec
        engines = []

        async def start(*arguments, **options):
            engines.append(arguments[1])
            return await original(*arguments, **options)
        recording = spawned(start)[1]
        with recording:
            status = render(dot=SAMPLE, engine='neato')[0]
        self.assertEqual((status, engines), (200, ['-Kneato']))

    def test_with_a_process_limit_from_the_environment_at_most_that_many_processes_run_at_once_and_each_request_returns_200(self):
        original = asyncio.create_subprocess_exec
        started, running = [], []

        async def paused(*arguments, **options):
            process = await original(sys.executable, '-c', PAUSE, **options)
            started.append(process)
            running.append(sum(1 for each in started if each.returncode is None))
            return process

        async def requests():
            transport = httpx2.ASGITransport(app=server.app)
            async with httpx2.AsyncClient(transport=transport, base_url='http://server') as client:
                answers = await asyncio.gather(*(client.post('/render', json={'dot': SAMPLE}) for _ in range(5)))
            return [answer.status_code for answer in answers]
        with patch('server.asyncio.create_subprocess_exec', paused), configured(PROCESS_LIMIT='2'):
            statuses = asyncio.run(requests())
        self.assertEqual((statuses, max(running)), ([200] * 5, 2))

    def test_the_sample_returns_200_with_a_png_or_an_svg_in_base64_and_no_warnings(self):
        png_status, png = render(dot=SAMPLE)
        svg_status, svg = render(dot=SAMPLE, format='svg')
        self.assertEqual((png_status, output(png)[:8], png.get('warnings')), (200, PNG_SIGNATURE, ''))
        self.assertEqual(
            (svg_status, root_tag(output(svg)), svg.get('warnings')), (200, '{http://www.w3.org/2000/svg}svg', ''),
        )

    def test_graphviz_warnings_return_200_with_the_png_and_the_warning_text(self):
        status, answer = render(dot='digraph { a [shape=nosuchshape] }')
        self.assertEqual(
            (status, output(answer)[:8], answer.get('warnings')),
            (200, PNG_SIGNATURE, 'Warning: using box for unknown shape nosuchshape'),
        )

    def test_graphviz_warnings_are_cut_at_the_message_limit_from_the_environment(self):
        with configured(MESSAGE_LIMIT='20'):
            answer = render(dot='digraph { a [shape=nosuchshape] }')[1]
        self.assertEqual(answer.get('warnings'), 'Warning: using box f')

    def test_a_dot_syntax_error_returns_422_with_the_graphviz_message_also_when_graphviz_stops_reading_early(self):
        cases = (
            ('short text', 'digraph {', 'Error: <stdin>: syntax error in line 1'),
            ('error before more text than the pipe holds', 'digraph { ] }\n' + '// filler\n' * 9000,
             "Error: <stdin>: syntax error in line 1 near ']'"),
        )
        for case, source, message in cases:
            with self.subTest(case=case):
                self.assertEqual(render(dot=source), (422, {'error': 'graphviz', 'message': message}))

    def test_a_body_over_the_request_limit_from_the_environment_returns_413_and_starts_no_graphviz(self):
        processes, recording = spawned()
        with recording, configured(REQUEST_LIMIT='100'):
            status = call(body=json.dumps({'dot': SAMPLE}).encode())[0]
        self.assertEqual((status, processes), (413, []))

    def test_a_request_that_fails_validation_returns_400_request_and_starts_no_graphviz(self):
        processes, recording = spawned()
        with recording:
            answer = render(dot=SAMPLE, engine='-o/tmp/x')
        self.assertEqual((answer, processes), ((400, {'error': 'request', 'message': ''}), []))

    def test_a_file_named_through_image_shapefile_or_imagepath_returns_200_and_through_img_422_with_no_image_in_the_svg(self):
        with tempfile.TemporaryDirectory() as folder:
            picture = Path(folder) / 'picture.png'
            made = subprocess.run(
                [server.COMMAND, '-Tpng'], input=b'digraph { a }', capture_output=True, env={'PATH': '/usr/bin', 'HOME': '/tmp'},
                check=True,
            )
            picture.write_bytes(made.stdout)
            cases = (
                ('image', f'digraph {{ a [image="{picture}", label=""] }}', 200),
                ('shapefile', f'digraph {{ a [shape=custom, shapefile="{picture}"] }}', 200),
                ('IMG', f'digraph {{ a [shape=plaintext, label=<<TABLE><TR><TD><IMG SRC="{picture}"/></TD></TR></TABLE>>] }}', 422),
                ('imagepath', f'digraph {{ imagepath="{folder}"; a [image="picture.png", label=""] }}', 200),
            )
            for case, source, expected in cases:
                with self.subTest(case=case):
                    status, answer = render(dot=source, format='svg')
                    self.assertEqual((status, '<image' in output(answer).decode()), (expected, False))

    def test_a_process_over_the_time_limit_from_the_environment_returns_422_time_and_is_killed(self):
        original = asyncio.create_subprocess_exec

        async def slow(*arguments, **options):
            return await original(sys.executable, '-c', SLEEP, **options)
        processes, recording = spawned(slow)
        with recording, configured(TIME_LIMIT='0.5'):
            answer = render(dot=SAMPLE)
        self.assertEqual(
            (answer, [process.returncode for process in processes]),
            ((422, {'error': 'time', 'message': ''}), [-signal.SIGKILL]),
        )

    def test_a_result_over_the_output_limit_from_the_environment_returns_422_size_and_its_process_is_killed(self):
        processes, recording = spawned()
        with recording, configured(OUTPUT_LIMIT='100000'):
            answer = render(dot=complete_graph(30), format='svg')
        self.assertEqual(
            (answer, [process.returncode for process in processes]),
            ((422, {'error': 'size', 'message': ''}), [-signal.SIGKILL]),
        )

    def test_a_graphviz_process_killed_from_outside_returns_422_memory(self):
        original = asyncio.create_subprocess_exec

        async def killed(*arguments, **options):
            return await original(sys.executable, '-c', KILL_ITSELF, **options)
        recording = spawned(killed)[1]
        with recording:
            answer = render(dot=SAMPLE)
        self.assertEqual(answer, (422, {'error': 'memory', 'message': ''}))

    def test_a_graphviz_failure_without_a_message_returns_422_graphviz_with_no_message(self):
        with patch.object(server, 'COMMAND', 'false'):
            answer = render(dot=SAMPLE)
        self.assertEqual(answer, (422, {'error': 'graphviz', 'message': ''}))


if __name__ == '__main__':
    unittest.main()
