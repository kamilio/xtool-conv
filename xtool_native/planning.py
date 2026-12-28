"""Verify Studio's layer-order contract on four owned rectangles, entirely offline.

This is a synthetic capability test, not an arbitrary .xs job compiler. It never
starts Studio, an algorithm server, or a device connection. The native library
runs only after macOS confinement and its negative probes succeed.
"""

import ctypes
import errno
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
from zipfile import ZipFile


RESOURCES = Path('/Applications/xTool Studio.app/Contents/Resources')
PLANNER = RESOURCES / 'tools/algo-server/plugins/algo-path-planning-plugin/lib_path_planning.dylib'
PLANNER_HASH = '06a89fbfae751091f41f712b8e2d79c12cfb1552de39e19f9c10c59c6afd6a2e'
BASE_HASH = '96208b8f902fd08cace560c2e761031fceca883316a3fe78ef8b618d809efdd4'
ROUTER_HASH = 'd6d4ee1d563159b4426122c6d32c7cf125c046a6e3d8a32723ccd95a4e05b95e'


def _layer_ids():
    with ZipFile(RESOURCES / 'exts.zip') as archive:
        base = archive.read('ext-runtime/16a7d4c988a3/xcs-ext-base.js')
    with (RESOURCES / 'app.asar').open('rb') as archive:
        prefix = archive.read(16)
        header = json.loads(archive.read(struct.unpack('<I', prefix[12:16])[0]))
        package = header['files']['package.json']
        archive.seek(8 + struct.unpack('<I', prefix[4:8])[0] + int(package['offset']))
        version = json.loads(archive.read(package['size']))['version']
        if version != '1.9.11':
            raise ValueError(f'Unsupported Studio version {version}; verified planning runtime is 1.9.11')
        entry = header
        for name in '.vite/renderer/editor/static/js/router.BKISUl48.js'.split('/'):
            entry = entry['files'][name]
        archive.seek(8 + struct.unpack('<I', prefix[4:8])[0] + int(entry['offset']))
        router = archive.read(entry['size'])
    if sha256(base).hexdigest() != BASE_HASH or sha256(router).hexdigest() != ROUTER_HASH:
        raise ValueError('Unsupported Studio planning source hashes; re-verify native layer ordering')
    # Execute the unchanged pure getter, mode switch, reversal, and grouping
    # methods. Their lodash array operations use standard JS adapters here;
    # no editor, extension entry point, renderer, or app globals are evaluated.
    script = r'''
const fs = require('node:fs'), vm = require('node:vm');
if (Number(process.versions.node.split('.')[0]) < 22) throw Error('Node.js 22 or newer required');
const {base, router} = JSON.parse(fs.readFileSync(0, 'utf8'));
function between(s, a, b) { const start=s.indexOf(a); const end=s.indexOf(b,start);
  if(start<0 || end<0) throw Error('Unsupported native planning source contract');
  return s.slice(start,end); }
const code = `
const Mk={CUSTOM:'custom',AUTO:'auto'}, jAe={LAYER:'layer'};
const bn=(a,f)=>a.map(f),Lae=Object.entries,oc=(a,f)=>a.slice().sort((a,b)=>f(a)-f(b)),yT=(a,f)=>a.findIndex(f);
const ${between(base,'mA=',',hA=')};
${between(base,'var xSe=Array.prototype.reverse;','var VT=')}
const getter={${between(router,'layerOrder(){let e=this.currentCanvasData',',canvasIds')}};
const parser={${between(base,'groupByLayer(e)','_addtionalPriority')}};
getter.currentCanvasData={layerData:{a:{order:2},b:{order:4},c:{order:1},d:{order:3}}};
const order=getter.layerOrder();
const result={};
for(const mode of ['auto','custom']){
 parser.layerOrder=BT([...order]);parser.isGroupByLayer=mA(mode,'layer',true);
 const elements=['a','b','c','d'].map(layerTag=>({elementConfig:[{layerTag}],processingParams:{}}));
 parser.groupByLayer(elements);result[mode]=elements.map(e=>e.processingParams.layer_id);
}
result;`;
console.log(JSON.stringify(vm.runInNewContext(code,{}, {timeout:1000})));
'''
    node = shutil.which('node')
    if node is None:
        raise ValueError('Native layer-order check requires Node.js 22 or newer')
    result = subprocess.run([node, '-e', script], input=json.dumps({
        'base': base.decode(), 'router': router.decode(),
    }).encode(), capture_output=True, timeout=10)
    if result.returncode:
        raise ValueError('Native layer-order source probe failed: ' + result.stderr.decode()[-1500:])
    ranks = json.loads(result.stdout)
    if ranks != {'auto': [1, 1, 1, 1], 'custom': [3, 1, 4, 2]}:
        raise ValueError(f'Native layer-order source contract changed: {ranks}')
    return ranks


def _fixture(root, ranks):
    manifest = {
        'head': '# Owned offline rectangles\nG90\nG0 F3000\n', 'tail': 'M5\n',
        'params': {'processMode': 'LASER_PLANE', 'start': {'x': 0, 'y': 0, 'z': 0},
                   'size': {'w': 498, 'h': 330}, 'offset': {'x': 0, 'y': 0},
                   'rotate': False, 'accel': 3200, 'maxPower': 1000, 'overScan': False,
                   'delta': .1, 'neg_sign': 0, 'swap_xy': 0, 'enableRelative': False},
        'material_h': 0, 'z_origin': 0, 'elements': [],
        'processingData': {'pathPlanning': 'custom', 'isProcessByLayer': True},
    }
    for index, rank in enumerate(ranks):
        x = 10 + index * 20
        name = f'rect-{rank}'
        manifest['elements'].append({
            'id': name, 'type': 'Vector', 'filename': name + '.svg',
            'planningMode': 'InsideFirst', 'x': x, 'y': 10, 'width': 5, 'height': 7,
            'oWidth': 5, 'oHeight': 7, 'isFill': False, 'processIgnore': False,
            'processingType': 'VECTOR_CUTTING', 'processingLightSource': 'blue',
            'power': 1000, 'speed': 300, 'repeat': 1, 'powerMinMaxRange': [0, 1000],
            'layer_id': rank, 'priority_id': 22, 'z': 0,
            'head': '# VECTOR START\nG90\nM3\n', 'tail': '',
        })
        (root / (name + '.svg')).write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{x-.5} 9.5 6 8" width="6" height="8">'
            f'<path fill="none" stroke="#000" stroke-width="0.2" d="M{x} 10H{x+5}V17H{x}Z"/></svg>')
    (root / 'manifest.json').write_text(json.dumps(manifest))


def _worker(root):
    import resource

    os.chdir(root)
    # A private socket fixture makes the Unix-connect denial meaningful. It is
    # closed before vendor code loads; no app/device endpoint is ever accessed.
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind('listener.sock')
    listener.listen(1)
    profile = ('(version 1) (deny default) '
               '(allow file-read* (subpath ' + json.dumps(str(root)) + ') '
               '(subpath ' + json.dumps(str(Path(sys.base_prefix).resolve())) + ') '
               '(subpath "/System/Library") (subpath "/usr/lib") '
               '(literal ' + json.dumps(str(PLANNER)) + ')) '
               '(allow file-write* (subpath ' + json.dumps(str(root)) + '))')
    sandbox = ctypes.CDLL('/usr/lib/libsandbox.1.dylib', use_errno=True)
    sandbox.sandbox_init.argtypes = [ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p)]
    sandbox.sandbox_init.restype = ctypes.c_int
    error = ctypes.c_char_p()
    if sandbox.sandbox_init(profile.encode(), 0, ctypes.byref(error)) != 0:
        raise ValueError(f'Native planning confinement unavailable: {error.value!r}')
    probes = {}

    def denied(name, operation):
        try:
            operation()
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EACCES):
                raise
            probes[name] = True
        else:
            raise ValueError(f'Native planning confinement failed: {name} was allowed')

    (root / 'positive.txt').write_text('ok')
    assert (root / 'positive.txt').read_text() == 'ok'
    sentinel = root.parent / 'outside.txt'
    denied('outside_read', sentinel.read_bytes)
    denied('outside_write', lambda: sentinel.write_bytes(b'changed'))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        denied('network_connect', lambda: sock.connect(('127.0.0.1', 0)))
        denied('network_bind', lambda: sock.bind(('127.0.0.1', 0)))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        denied('unix_connect', lambda: sock.connect('listener.sock'))
        denied('unix_bind', lambda: sock.bind('forbidden.sock'))
    listener.close()
    os.unlink('listener.sock')

    def fork():
        pid = os.fork()
        if pid == 0:
            os._exit(99)
        os.waitpid(pid, 0)

    def spawn():
        os.waitpid(os.posix_spawn('/usr/bin/true', ['/usr/bin/true'], {}), 0)

    denied('fork', fork)
    denied('spawn', spawn)
    denied('exec', lambda: os.execve(sys.executable, [sys.executable, '-I', '-B', '-c',
                                                         'raise SystemExit(99)'], {}))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
    resource.setrlimit(resource.RLIMIT_FSIZE, (10 * 1024 * 1024, 10 * 1024 * 1024))
    if sha256(PLANNER.read_bytes()).hexdigest() != PLANNER_HASH:
        raise ValueError('Unsupported native planning library hash; re-verify before execution')

    # Embedded plugin manifest and ARM64 ABI: 24-byte input/output structs.
    # Return strings belong to vendor thread-local storage: copy, never free.
    class Input(ctypes.Structure):
        _fields_ = [('dir', ctypes.c_char_p), ('dst', ctypes.c_char_p), ('manifest', ctypes.c_char_p)]

    class Output(ctypes.Structure):
        _fields_ = [('code', ctypes.c_int32), ('message', ctypes.c_char_p), ('data', ctypes.c_char_p)]

    assert ctypes.sizeof(Input) == ctypes.sizeof(Output) == 24
    assert [getattr(Input, k).offset for k in ('dir', 'dst', 'manifest')] == [0, 8, 16]
    assert [getattr(Output, k).offset for k in ('code', 'message', 'data')] == [0, 8, 16]
    compiler = ctypes.CDLL(str(PLANNER))
    compiler.genGCodeSync.argtypes = [ctypes.POINTER(Input), ctypes.POINTER(Output)]
    compiler.genGCodeSync.restype = ctypes.c_int
    args = Input(os.fsencode(str(root) + '/'), os.fsencode(root / 'output.gcode'), b'manifest.json')
    result = Output()
    status = compiler.genGCodeSync(ctypes.byref(args), ctypes.byref(result))
    if status != 0 or result.code != 0:
        raise ValueError(f'Native planning failed ({status}/{result.code}): {result.message!r}')
    (root / 'result.json').write_text(json.dumps({'confinement': probes, 'native_code': result.code}))


def check_native_layer_order():
    """Prove the installed native compiler orders four synthetic cut layers.

    The test checks source rank conversion and actual G1 contours, including no
    repeated cutting edges. It does not compile user projects or verify their
    renderer-to-manifest conversion, raster engraving, curves, or device setup.
    """
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        raise ValueError('Native planning regression requires Apple Silicon macOS')
    if not PLANNER.is_file() or sha256(PLANNER.read_bytes()).hexdigest() != PLANNER_HASH:
        raise ValueError('Unsupported native planning library; installed verified Studio 1.9.11 is required')
    try:
        ranks = _layer_ids()
    except (OSError, KeyError, ValueError, struct.error) as exc:
        raise ValueError(f'Unsupported Studio planning source: {exc}') from None
    with tempfile.TemporaryDirectory(prefix='.native-planning-', dir=Path.cwd()) as directory:
        outer = Path(directory)
        (outer / 'outside.txt').write_text('owned confinement sentinel')
        root = outer / 'task'
        root.mkdir()
        _fixture(root, ranks['custom'])
        try:
            with (root / 'worker-log.txt').open('wb') as log:
                result = subprocess.run([sys.executable, '-I', '-B', str(Path(__file__).resolve()),
                                         '--worker', str(root)], stdout=log, stderr=subprocess.STDOUT,
                                        timeout=45, env={'TMPDIR': str(root)})
        except subprocess.TimeoutExpired:
            raise ValueError('Confined native planning exceeded 45 seconds') from None
        if result.returncode:
            details = (root / 'worker-log.txt').read_text(errors='replace')[-2000:]
            raise ValueError(f'Confined native planning failed ({result.returncode}): {details}')
        if (outer / 'outside.txt').read_text() != 'owned confinement sentinel':
            raise ValueError('Native planning confinement sentinel changed')
        report = json.loads((root / 'result.json').read_text())
        contours = []
        blocks = (root / 'output.gcode').read_text().split('# VECTOR START')
        if len(blocks) != 5 or re.search(r'^G[123](?=[XYZSFM])', blocks[0], re.M):
            raise ValueError('Native synthetic output has unexpected cutting blocks')
        for block in blocks[1:]:
            x = y = None
            laser_on, power = False, 0
            edges = []
            for line in block.splitlines():
                if line == 'M3':
                    laser_on = True
                elif line == 'M5':
                    laser_on = False
                motion = re.match(r'G(\d+)', line)
                if motion and int(motion[1]) not in (0, 1, 90):
                    raise ValueError(f'Unexpected native synthetic motion command: {line}')
                command = re.match(r'G([01])(?=[XYZSFM]|$)', line)
                if not command:
                    continue
                words = {k: float(v) for k, v in re.findall(r'([XYZSF])(-?\d+(?:\.\d+)?)', line)}
                power = words.get('S', power)
                nx, ny = words.get('X', x), words.get('Y', y)
                if (command[1] == '1' and laser_on and power > 0 and x is not None
                        and y is not None and (nx, ny) != (x, y)):
                    edges.append(((x, y), (nx, ny)))
                x, y = nx, ny
            if (len(edges) != 4 or len({tuple(sorted(edge)) for edge in edges}) != 4
                    or edges[0][0] != edges[-1][1] or sum(math.dist(a, b) for a, b in edges) != 24):
                raise ValueError('Native synthetic rectangle has missing, repeated, or changed cutting edges')
            left = min(point[0] for edge in edges for point in edge)
            corners = [(left, 10), (left + 5, 10), (left + 5, 17), (left, 17)]
            expected = {tuple(sorted((corners[i], corners[(i + 1) % 4]))) for i in range(4)}
            if {tuple(sorted(edge)) for edge in edges} != expected:
                raise ValueError('Native synthetic rectangle coordinates changed')
            contours.append(left)
        if contours != [30, 70, 10, 50]:
            raise ValueError(f'Native cut layer execution order changed: rectangle X positions {contours}')
        return {**report, 'capability': 'synthetic rectangle layer order only; no user-project planning',
                'library_hash': PLANNER_HASH, 'source_layer_ids': ranks,
                'executed_layer_ids': [1, 2, 3, 4], 'cut_segments': 16, 'cut_length_mm': 96}


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[1] != '--worker':
        raise SystemExit('Use check_native_layer_order(); no arbitrary project compilation is supported')
    _worker(Path(sys.argv[2]).resolve())
