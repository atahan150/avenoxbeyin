#!/usr/bin/env python3
"""PreToolUse: doğrudan yazmaları süzer. Kabuk çalıştırmaz, günlük tutmaz.

Tam bir kabuk yorumlayıcısı veya dosya sistemi erişim denetimi değildir.
Dinamik yollar, dolaylı betikler, sabit bağlar ve yarışlar kapsam dışıdır.
"""
import ast
import json
import os
from pathlib import Path
import re
import shlex
import sys
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parent))
import araclar

HOME = Path.home()
BRAIN = HOME / 'Genel/ikinci-beyin'
PROJECTS = HOME / '.claude' / 'projects'
ROOTS = (BRAIN/'kasa', BRAIN/'avenox', BRAIN/'bekci',
         HOME/'.codex/memories', HOME/'.gemini/antigravity-cli/knowledge')
PATCH = re.compile(r'^\*\*\* (?:Add File|Update File|Delete File|Move to):[ \t]*(.+)$', re.M)
HAFIZA = re.compile(r'(?:^|[|;&\n])\s*(?:(?:~|\$HOME|' + re.escape(str(HOME)) + r')/\.local/bin/)?'
                    + araclar.hafiza_deseni() + r'(?:\s|<|[;|&]|$)')
SAHIP = re.compile(r'(?:^|[\s/;&|("\'`])hafiza\s+(?:tasi|oneri-ret|oneri-kabul|gece-geri|gece|panel-kapat|panel)\b')
SAHIP_AKTAR = re.compile(r'(?:^|[\s/;&|("\'`])aktar\.py\s+(?:bagla|bagla-geri)\b')
SAHIP_REASON = 'Bu komut yalnız sahibin. Sahip kendi kabuğunda ! ile çalıştırır.'
SHELL_TOOLS = ('bash', 'shell', 'execcommand', 'runcommand', 'runshellcommand', 'shellcommand',
               'powershell', 'localshell', 'executecommand', 'terminal')
REASON = 'Hafıza alanına doğrudan yazma kapalı. Kayıt için hafiza aracını kullan.'


def absolute(name, cwd):
    name = re.sub(r'^(?:~|\$HOME|\$\{HOME\})(?=/|$)', lambda _: str(HOME), name)
    return cwd / name


def protected(name, cwd):
    if not name:
        return False
    path = absolute(name, cwd)
    # Bağın kendisi (silme/değiştirme) ve hedefi ayrı ayrı önemlidir.
    clean = Path(os.path.normpath(path))
    candidates = [clean, path.resolve(), path.parent.resolve()/path.name]
    candidates.extend(parent.resolve() for parent in clean.parents if parent.is_symlink())
    roots = ROOTS + tuple(root.resolve() for root in ROOTS)
    for candidate in candidates:
        if any(candidate.is_relative_to(root) for root in roots):
            return True
        for projects in (PROJECTS, PROJECTS.resolve()):
            if candidate.is_relative_to(projects):
                parts = candidate.relative_to(projects).parts
                if len(parts) >= 2 and parts[1] == 'memory':
                    return True
    return False


def patch_denied(text, cwd):
    return any(protected(name.strip(), cwd) for name in PATCH.findall(text))


def python_denied(code, cwd):
    """Sabit open ve Path çağrılarını çalıştırmadan incele."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            tree = ast.parse(code)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        method = getattr(node.func, 'attr', getattr(node.func, 'id', ''))
        if method not in ('open', 'write_text', 'write_bytes', 'touch', 'unlink', 'mkdir'):
            continue
        obj = getattr(node.func, 'value', None)
        args = list(node.args)
        if isinstance(obj, ast.Call) and obj.args:
            target = obj.args[0]
        elif args:
            target = args.pop(0)
        else:
            continue
        if method == 'open':
            mode = next((k.value for k in node.keywords if k.arg == 'mode'), args[0] if args else None)
            if not any(c in str(getattr(mode, 'value', '')) for c in 'wax+'):
                continue
        if isinstance(target, ast.Constant) and isinstance(target.value, str) and protected(target.value, cwd):
            return True
    return False


def command_denied(words, cwd):
    while words and (words[0] in ('env', 'command', 'sudo', 'exec') or
                     re.match(r'^\w+=', words[0])):
        words = words[1:]
    if not words:
        return False
    cmd = Path(words[0]).name
    args = words[1:]
    if cmd in ('sh', 'bash', 'zsh', 'dash'):
        return any(shell_denied(args[i+1], cwd) for i, opt in enumerate(args[:-1])
                   if opt.startswith('-') and 'c' in opt)
    if cmd.startswith('python'):
        for i,opt in enumerate(args):
            m=re.match(r'^-[a-zA-Z]*?c(.*)$',opt,re.S)
            if m:return python_denied(m[1] or args[i+1],cwd)
            if not opt.startswith('-'):break
    if cmd == 'apply_patch':
        return any(patch_denied(arg, cwd) for arg in args)
    paths = [arg for arg in args if not arg.startswith('-')]
    if cmd in ('cp', 'install', 'ln', 'rsync', 'mv'):
        for i, arg in enumerate(args):
            if arg.startswith('-t') and len(arg)>2 and protected(arg[2:],cwd):
                return True
            if arg in ('-t', '--target-directory') and protected(args[i+1], cwd):
                return True
            if arg.startswith('--target-directory=') and protected(arg.split('=', 1)[1], cwd):
                return True
        if cmd != 'mv' and not (cmd == 'install' and '-d' in args):
            paths = paths[-1:]
    elif cmd == 'sed':
        if not any(a.startswith(('-i', '--in-place')) or re.match(r'^-[a-zA-Z]+i', a) for a in args):
            return False
    elif cmd in ('curl', 'wget'):
        option = '-o' if cmd == 'curl' else '-O'
        paths = [args[i+1] for i, a in enumerate(args[:-1])
                 if a in (option, '--output', '--output-document')]
        paths.extend(a[2:] for a in args if a.startswith(option) and len(a)>2)
        paths.extend(a.split('=',1)[1] for a in args if a.startswith(('--output=','--output-document=')))
    elif cmd == 'dd':
        paths = [a[3:] for a in args if a.startswith('of=')]
    elif cmd not in ('touch', 'tee', 'rm', 'rmdir', 'mkdir', 'unlink', 'truncate',
                     'chmod', 'chown', 'chgrp', 'append', 'patch'):
        return False
    return any(protected(path, cwd) for path in paths)


def shell_denied(text, cwd):
    if isinstance(text, list):
        return command_denied(text, cwd)
    # Belge gövdesini kabuk komutlarından ayır, ilgili komutla birlikte incele.
    documents = {}

    def separate(match):
        marker = f'__HEREDOC_{len(documents)}__'
        documents[marker] = match[3]
        return ' ' + marker + ' ' + match[2] + '\n'

    text = re.sub(r"""(?<!<)<<-?[ \t]*['"]?(\w+)['"]?([^\n]*)\n(.*?)^\t*\1[ \t]*$""",
                  separate, text, flags=re.M | re.S)
    lexer = shlex.shlex(text, posix=True, punctuation_chars=';&|()<>\n')
    lexer.whitespace = ' \t\r'
    lexer.whitespace_split = True
    lexer.commenters = ''
    words = []
    for token in lexer:
        if token in documents:
            body = documents[token]
            if 'apply_patch' in [Path(w).name for w in words] and patch_denied(body, cwd):
                return True
            if any(Path(w).name.startswith('python') for w in words) and python_denied(body, cwd):
                return True
        elif '>' in token and re.fullmatch(r'[<>&|()]+', token):
            if protected(next(lexer, ''), cwd):
                return True
        elif re.fullmatch(r'[;&|()\n]+', token):
            if command_denied(words, cwd):
                return True
            if words and words[0] in ('cd', 'pushd'):
                cwd = absolute(words[-1], cwd) if len(words) > 1 else HOME
            words = []
        else:
            words.append(token)
    return command_denied(words, cwd)


def normalize(key):
    return key.lower().replace('_', '').replace('-', '')


def denied(event):
    call = event.get('toolCall') or {}
    tool = normalize(call.get('name') or event.get('tool_name') or event.get('toolName', ''))
    data = call.get('args', event.get('tool_input', event.get('toolInput', {})))
    args = {normalize(k): v for k, v in data.items()} if isinstance(data, dict) else {'input': data}
    cwd = absolute(event.get('cwd') or '.', Path.cwd())
    cwd = absolute(args.get('workdir') or args.get('cwd') or args.get('workingdirectory') or '.', cwd)
    if tool.endswith('applypatch'):
        return patch_denied(args.get('patch') or args.get('input') or args.get('text') or args.get('patchtext') or '', cwd)
    if tool in SHELL_TOOLS:
        return shell_denied(args.get('cmd') or args.get('command') or args.get('commandline')
                            or args.get('input') or '', cwd)
    if tool.endswith(('write', 'edit', 'writefile', 'writetofile', 'replacefilecontent',
                      'editfile', 'replace', 'createfile', 'deletefile', 'movefile',
                      'appendfile', 'renamefile', 'createdirectory')):
        return any(protected(value, cwd) for key, value in args.items()
                   if key in ('path', 'filepath', 'targetfile', 'notebookpath', 'absolutepath',
                              'destination', 'source', 'targetpath', 'filename', 'newpath', 'file', 'target')
                   and isinstance(value, str))
    return False


def owner_match(text):
    plain = re.sub(r'\\\n', '', text)
    plain = re.sub(r'[\'"\\]', '', plain).replace('`', ' ')
    return any(r.search(t) for r in (SAHIP, SAHIP_AKTAR) for t in (text, plain))


def owner_only(event):
    """Sahip-yalnız alt komutlar hiçbir komut alanında geçmemeli."""
    call = event.get('toolCall') or {}
    tool = normalize(call.get('name') or event.get('tool_name') or event.get('toolName', ''))
    data = call.get('args') or event.get('tool_input') or event.get('toolInput') or {}
    fields = ('command', 'cmd', 'commandline')
    if tool in SHELL_TOOLS:  # Dosya yazan araçların metni komut değildir.
        fields += ('input',)
        if not isinstance(data, dict):
            data = {'input': data}
    if not isinstance(data, dict):
        return False
    for field, value in data.items():
        if normalize(field) not in fields:
            continue
        if isinstance(value, list) and all(isinstance(w, str) for w in value):
            value = ' '.join(value)
        if isinstance(value, str) and owner_match(value):
            return True
    return False


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ('claude', 'codex', 'agy'):
        return 2
    try:
        event=json.load(sys.stdin)
        if sys.argv[1]=='agy' and (event.get('toolCall') or {}).get('name')=='call_mcp_tool':
            sys.path.insert(0,str(Path(__file__).resolve().parent))
            import baglam
            baglam.bind_workspace(event)
        if owner_only(event):
            return refuse(SAHIP_REASON)
        if not denied(event):
            data=(event.get('toolCall') or {}).get('args') or event.get('tool_input') or event.get('toolInput') or {}
            if isinstance(data,dict):
                for field,cmd in data.items():
                    if isinstance(cmd,list) and all(isinstance(w,str) for w in cmd):
                        cmd=cmd[-1] if len(cmd)>2 and cmd[-2].endswith('c') else ' '.join(cmd)
                    if normalize(field) in ('command','cmd','commandline') and isinstance(cmd,str) and HAFIZA.search(cmd):
                        sys.path.insert(0,str(Path(__file__).resolve().parent))
                        import baglam
                        try:
                            baglam.capture(sys.argv[1],event)
                        except ValueError:
                            return refuse('Oturum doğrulanamadı. Hafıza önerisi gönderilmedi.')
            return 0  # Diğer kancaların ve istemcinin kararını değiştirme.
    except (ValueError, TypeError, AttributeError, OSError, RuntimeError, IndexError):
        pass  # Bozuk girdi veya çözülemeyen yol için ayrıntı sızdırmadan reddet.
    return refuse(REASON)


def refuse(reason):
    if sys.argv[1] == 'agy':
        output = dict(decision='deny', reason=reason)
    else:
        output = dict(hookSpecificOutput=dict(hookEventName='PreToolUse',
                      permissionDecision='deny', permissionDecisionReason=reason))
    print(json.dumps(output))
    return 0


if __name__ == '__main__':
    sys.exit(main())
