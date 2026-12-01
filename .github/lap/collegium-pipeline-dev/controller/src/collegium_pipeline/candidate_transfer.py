"""Pinned producer checks and tool-artifact transfer; no model copying of file bodies."""

import base64
import hashlib
import json
import re
import zlib
from dataclasses import asdict
from pathlib import Path

from .candidate_artifacts import decode_candidate, read_envelope
from .domain import PolicyError, digest

PROGRAM = r"""
import base64,hashlib,json,os,signal,subprocess,tempfile,textwrap,zlib
from pathlib import Path
p=json.loads(PARAMETERS)
canonical=lambda v:json.dumps(v,sort_keys=True,separators=(',',':')).encode()
sha=lambda b:hashlib.sha256(b).hexdigest()
meta=json.loads(Path(p['record']).read_text())
d=Path(meta['directory']).resolve()
assert d.name.startswith('collegium-source-') and d.is_dir()
def git(*args):
 value=subprocess.check_output(
  ['git',*args],cwd=d,text=True,stderr=subprocess.DEVNULL,timeout=60)
 return value if '-z' in args else value.strip()
assert git('rev-parse','HEAD')==p['head']
assert git('remote','get-url','origin')=='https://github.com/'+p['repository']+'.git'
def admitted(n):
 return (bool(n) and not any(x in ('','.','..','.git') for x in n.split('/')) and '\\' not in n
  and all(ord(c)>=32 for c in n)
  and any(n==a or (a.endswith('/') and n.startswith(a)) for a in p['allowed_paths']))
def changes():
 paths={n for n in (git('diff','--no-renames','--name-only','-z','HEAD')+
  git('ls-files','--others','--exclude-standard','-z')).split('\0') if n}
 assert paths and all(admitted(x) for x in paths), 'Candidate changed outside its admitted paths'
 files={}
 for name in sorted(paths):
  target=d/name
  assert target.is_file() and not any(x.is_symlink() for x in [target,*target.parents])
  assert target.resolve().is_relative_to(d)
  files[name]=target.read_bytes().decode('utf-8')
 return files
before=canonical(changes())
env=dict(os.environ)
if (d/'.nvmrc').is_file():
 version=(d/'.nvmrc').read_text().strip().removeprefix('v')
 node=Path(env.get('NVM_DIR',str(Path.home()/'.nvm')))/'versions/node'/('v'+version)/'bin'
 env['PATH']=str(node)+os.pathsep+env.get('PATH','')
rows=[]
for argv in p['commands']:
 with tempfile.NamedTemporaryFile(prefix='collegium-precommit-',delete=False) as log:
  child=subprocess.Popen(argv,cwd=d,env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
  try: code=child.wait(timeout=600)
  except subprocess.TimeoutExpired:
   os.killpg(child.pid,signal.SIGKILL);child.wait();code=124
  log.flush()
  size=os.fstat(log.fileno()).st_size
  content=os.pread(log.fileno(),size,0)
  rows.append({'command_digest':sha(canonical(argv)),'exit_code':code,'log_sha256':sha(content)})
  print('COLLEGIUM_CANDIDATE_CHECK='+json.dumps({'exit_code':code,'log_path':log.name}),flush=True)
 if code: raise SystemExit(2)
files=changes();raw=canonical(files)
assert raw==before, 'Validation changed candidate bytes'
assert len(raw)<=1000000
encoded=base64.b64encode(zlib.compress(raw,9)).decode()
parts=[encoded[n:n+24000] for n in range(0,len(encoded),24000)]
for n,part in enumerate(parts):
 path=Path(p['part_prefix']+str(n).zfill(3)+'.b64')
 assert not path.is_symlink()
 path.write_text(textwrap.fill(part,76)+'\n');path.chmod(0o600)
manifest={'schema_version':'candidate-export/v1','encoding':'zlib-base64','sha256':sha(raw),
 'raw_bytes':len(raw),'parts':len(parts),'precommit':{'head':p['head'],'results':rows}}
path=Path(p['manifest']);assert not path.is_symlink()
path.write_text(json.dumps(manifest,indent=2)+'\n');path.chmod(0o600)
print('COLLEGIUM_CANDIDATE_EXPORT='+json.dumps({'manifest_digest':sha(canonical(manifest)),
 'sha256':sha(raw),'parts':len(parts)}),flush=True)
"""


def prepare(config, task, root, job_key, head, *, directory="/tmp"):
    from .delivery_workers import validation_commands

    prefix = str(Path(directory) / ("collegium-qa-" + digest([root, job_key, head])[:24]))
    contract = {"manifest": prefix + ".manifest.json", "part_prefix": prefix + ".part-"}
    parameters = {
        **contract,
        "record": prefix + ".checkout.json",
        "head": head,
        "repository": config["repository"],
        "allowed_paths": config["allowed_paths"],
        "commands": validation_commands(config),
    }
    script = PROGRAM.replace("PARAMETERS", repr(json.dumps(parameters)), 1).lstrip()
    script_path = prefix + ".export.py"
    command = (
        "python3 - <<'COLLEGIUM_CANDIDATE'\n"
        "import hashlib\nfrom pathlib import Path\n"
        + "p="
        + repr(script_path)
        + "\nb=Path(p).read_bytes()\n"
        + "assert hashlib.sha256(b).hexdigest()=="
        + repr(hashlib.sha256(script.encode()).hexdigest())
        + "\nexec(compile(b,p,'exec'),{'__name__':'__main__'})\nCOLLEGIUM_CANDIDATE"
    )
    extra = {
        "record_path": parameters["record"],
        "task_path": prefix + ".task.json",
        "script_path": script_path,
        "task_data": base64.b64encode(zlib.compress(json.dumps(asdict(task)).encode(), 9)).decode(),
        "script_data": base64.b64encode(zlib.compress(script.encode(), 9)).decode(),
    }
    return extra, {**contract, "command": command, "head": head}


def _text(event):
    value = event.get("content", "")
    return value if isinstance(value, str) else "".join(p.get("text", "") for p in value)


def resolve(observed, contract, reference, commands):
    events = observed["events"]
    uses = {
        e["tool_use_id"]: (n, e) for n, e in enumerate(events) if e.get("type") == "agent.tool_use"
    }
    exports = []
    for n, event in enumerate(events):
        call = uses.get(event.get("tool_use_id"))
        if (
            event.get("type") == "agent.tool_result"
            and call
            and call[1].get("name") == "Bash"
            and call[1].get("input", {}).get("command") == contract["command"]
            and not event.get("is_error", False)
        ):
            for line in _text(event).splitlines():
                if line.startswith("COLLEGIUM_CANDIDATE_EXPORT="):
                    exports.append((n, json.loads(line.split("=", 1)[1])))
    if (
        not exports
        or set(reference) != {"manifest", "sha256"}
        or reference["manifest"] != contract["manifest"]
    ):
        raise PolicyError("Pinned candidate exporter evidence is missing")
    position, proof = exports[-1]

    def read(path):
        results = []
        for n, event in enumerate(events):
            call = uses.get(event.get("tool_use_id"))
            if (
                n > position
                and event.get("type") == "agent.tool_result"
                and call
                and call[1].get("name") == "Read"
                and call[1].get("input", {}).get("file_path") == path
                and not event.get("is_error", False)
            ):
                results.append(_text(event))
        if not results:
            raise PolicyError("Read every exported candidate part before the final result")
        return results[-1]

    manifest = read_envelope(read(contract["manifest"]))
    if (
        digest(manifest) != proof["manifest_digest"]
        or manifest["sha256"] != reference["sha256"]
        or manifest["sha256"] != proof["sha256"]
    ):
        raise PolicyError("Candidate manifest differs from the checked export")
    count = manifest["parts"]
    if type(count) is not int or not 1 <= count <= 64 or count != proof["parts"]:
        raise PolicyError("Invalid candidate part count")
    parts = []
    for n in range(count):
        content = read(contract["part_prefix"] + str(n).zfill(3) + ".b64")
        parts.append(
            "".join(re.sub(r"^\s*\d+\t", "", line).strip() for line in content.splitlines())
        )
    files = decode_candidate({**manifest, "data": "".join(parts)})
    checked = manifest["precommit"]
    if (
        checked["head"] != contract["head"]
        or [r.get("command_digest") for r in checked["results"]] != [digest(c) for c in commands]
        or not all(
            type(r.get("exit_code")) is int and r["exit_code"] == 0 for r in checked["results"]
        )
    ):
        raise PolicyError("Candidate precommit checks do not match the admitted commands")
    return files, {
        **checked,
        "manifest_digest": proof["manifest_digest"],
        "candidate_sha256": manifest["sha256"],
    }


def describe(packet, transfer):
    """Describe the pinned producer contract without model copying of file bodies."""
    packet["candidate_export"] = transfer
    packet["instructions"] = packet["instructions"].replace(
        "for implementing/fixing return payload.changes mapping regular text paths to "
        "entire new text (null deletes), within allowed_paths.",
        "for implementing/fixing return the checked artifact reference described below.",
    )
    packet["instructions"] += (
        " For this producer, read task_context_path from COLLEGIUM_CHECKOUT to parse "
        "the full task/source registers programmatically. After editing, run "
        "candidate_export.command VERBATIM, without cd or wrappers: "
        "it runs all precommit checks "
        "and exports the exact candidate bytes. Read the resulting manifest and EVERY "
        "part file (part_prefix + zero-padded index + '.b64') with Read. "
        "Pass ONLY file_path to Read: NO limit or offset; every part is under 2000 lines. "
        "The exporter Bash command must have NO cd prefix and NO echo/ls suffix. Return only "
        "payload.changes_export={manifest: candidate_export.manifest, sha256: the export "
        "sha256}; do NOT copy file bodies into the final answer. On failure return "
        "verdict fail with blockers and payload={}, never incomplete file text."
    )


def bootstrap(packet, checkout):
    """Recover exact input from the harness-owned original user message."""
    expected = hashlib.sha256(checkout.encode()).hexdigest()
    packet["checkout_payload_command"] = checkout
    command = """python3 - <<'COLLEGIUM_INPUT'
import hashlib,json,subprocess
from pathlib import Path
commands=set()
paths=list((Path.home()/'.claude/projects').glob('*/*.jsonl'))
assert len(paths)<=100
for path in paths:
 if path.is_symlink() or path.stat().st_size>16000000: continue
 with path.open() as stream:
  for line in stream:
   if len(line)>2000000: continue
   try: row=json.loads(line)
   except ValueError: continue
   if row.get('type')!='user': continue
   content=row.get('message',{}).get('content',[])
   parts=[{'text':content}] if isinstance(content,str) else content
   for part in parts:
    if not isinstance(part,dict): continue
    try: value=json.loads(part.get('text',''))
    except (ValueError,TypeError): continue
    if not isinstance(value,dict) or value.get('schema_version')!='delivery-packet/v1': continue
    payload=value.get('checkout_payload_command','')
    if hashlib.sha256(payload.encode()).hexdigest()==EXPECTED: commands.add(payload)
assert len(commands)==1, 'Original pinned input is missing or ambiguous'
subprocess.run(['bash','-lc',commands.pop()],check=True)
COLLEGIUM_INPUT""".replace("EXPECTED", repr(expected))
    packet["checkout_command"] = command
    packet["instructions"] += (
        " The short checkout_command reads the exact original payload from your own "
        "harness transcript and verifies its SHA. Never copy checkout_payload_command "
        "or task data into a tool call. Execute the short checkout_command verbatim."
    )
    front = (
        "schema_version",
        "instructions",
        "runtime_probe_command",
        "checkout_command",
        "candidate_export",
        "result_schema",
        "run_id",
        "job_key",
        "stage",
        "revision",
    )
    ordered = {k: packet[k] for k in front if k in packet}
    ordered.update({k: v for k, v in packet.items() if k not in ordered})
    packet.clear()
    packet.update(ordered)
    return command


def replay(journal, root, job_key, task, packet, checkout):
    """Keep the persisted artifact-worker input across bundle updates."""
    existing = journal.connection.execute(
        "SELECT id,config_digest FROM runs WHERE repository=? AND source='text' AND source_id=?",
        (task.repository, f"{root}:{job_key}"),
    ).fetchone()
    if existing:
        requests = [
            e["data"]["request"]
            for e in journal.events(existing["id"])
            if e["kind"] == "dispatch_request"
        ]
        if requests:
            original = json.loads(requests[0]["prompt"])
            if (
                len(requests) != 1
                or existing["config_digest"] != journal.get(root)["config_digest"]
                or any(
                    original.get(k) != packet.get(k)
                    for k in (
                        "schema_version",
                        "run_id",
                        "job_key",
                        "stage",
                        "revision",
                        "task",
                        "allowed_paths",
                        "result_schema",
                    )
                )
            ):
                raise PolicyError("Persisted worker request differs from the frozen admission")
            # Source updates may improve instructions for future jobs. The
            # already-created worker always retains its exact original packet.
            packet = original
            checkout = packet["checkout_command"]
    return packet, checkout
