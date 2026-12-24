"""Tek geçici profil için dar stdio MCP ve ayrı özgün kanca geçidi."""
import json
import socket
import sys


def unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def read(data):
    obj = json.loads(data.decode('utf-8'), object_pairs_hook=unique)
    if type(obj) is not dict:
        raise ValueError
    return obj


def schema(name, fields, description):
    properties = {key: {'type': kind} for key, kind in fields.items()}
    return dict(name=name, description=description,
                inputSchema=dict(type='object', properties=properties,
                                 required=list(fields), additionalProperties=False))


_ID = dict(request_id='string')
TOOLS = (
    schema('submit_candidate', dict(candidate='string'), 'Tek UTF-8 JSON adayını gönder.'),
    schema('project_check', _ID, 'Alındının kimliğiyle çalışma projesini denetle.'),
    schema('finish_turn', _ID, 'Aynı turun kesin sonucunu al.'),
    schema('confirm_result', dict(**_ID, confirmation='string', status='string', notify='boolean'),
           'Teslim alınan sonuç ve bildirim durumunu aynen doğrula.'),
)


def tool(params):
    if type(params) is not dict or set(params) != {'name', 'arguments'}:
        raise ValueError
    for item in TOOLS:
        if item['name'] != params['name']:
            continue
        args = params['arguments']
        props = item['inputSchema']['properties']
        if type(args) is not dict or args.keys() != props.keys():
            raise ValueError
        for k, v in args.items():
            if props[k]['type'] == 'boolean':
                if type(v) is not bool:
                    raise ValueError
            elif type(v) is not str or (k != 'candidate' and not 0 < len(v) <= 8192):
                raise ValueError
        return item['name'], args
    raise ValueError


def candidate_error(args):
    if len(args.get('candidate', '')) > 8192:
        return dict(status='error', reason='invalid_request', notify=False, target_kind='none')


def relay(path, payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as channel:
        channel.settimeout(80)
        channel.connect(path)
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8', 'backslashreplace')
        if len(data) > 32768 or channel.send(data) != len(data):
            raise ValueError
        return read(channel.recv(32768))


def mcp(path):
    ready = False
    for line in sys.stdin.buffer:
        if len(line) > 65536:
            raise ValueError
        packet = read(line)
        method = packet['method']
        if method == 'notifications/initialized':
            ready = True
            continue
        result = {}
        if method == 'initialize':
            result = dict(protocolVersion=packet['params']['protocolVersion'], capabilities={'tools': {}},
                          serverInfo=dict(name='bekci', version='1'))
        elif method == 'tools/list' and ready:
            result = dict(tools=TOOLS)
        elif method == 'tools/call' and ready:
            params = packet['params']
            # İstemci üstverisi yalnız stdio zarfına aittir.
            if type(params) is dict and '_meta' in params:
                if type(params.pop('_meta')) is not dict:
                    raise ValueError
            _, args = tool(params)
            reply = candidate_error(args) or relay(path, params)
            result = dict(content=[dict(type='text', text=json.dumps(reply))])
        elif method != 'ping':
            raise ValueError
        print(json.dumps(dict(jsonrpc='2.0', id=packet['id'], result=result)), flush=True)


if __name__ == '__main__':
    try:
        role, endpoint = sys.argv[1:]
        if role == 'mcp':
            mcp(endpoint)
        elif role == 'hook':
            raw = sys.stdin.buffer.read(32769)
            if len(raw) > 32768 or relay(endpoint, read(raw)) != {'ok': True}:
                raise ValueError
            print('{}')
        else:
            raise ValueError
    except Exception:
        sys.exit(1)
