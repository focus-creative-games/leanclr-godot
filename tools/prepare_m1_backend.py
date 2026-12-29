"""Prepare the publication-only Godot backend, typed reverse callbacks, and tiered AOT hash registry."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

ROOT = Path(__file__).resolve().parents[1]


def _normalize_sha256(value) -> str:
    if not isinstance(value, str):
        return ''
    text = value.strip().lower()
    if len(text) == 64 and all(ch in '0123456789abcdef' for ch in text):
        return text
    return ''


def _normalize_module_name(name: str) -> str:
    text = name.strip()
    if text.endswith('.dll.bytes'):
        text = text[:-len('.dll.bytes')]
    elif text.endswith('.dll'):
        text = text[:-len('.dll')]
    return text


def _load_hashes_from_json(path: Path) -> dict[str, str]:
    data = json.loads(path.read_text(encoding='utf-8'))
    result: dict[str, str] = {}
    if not isinstance(data, dict):
        return result

    def collect_mapping(mapping: dict):
        for raw_key, raw_val in mapping.items():
            if not isinstance(raw_key, str):
                continue
            mod = _normalize_module_name(raw_key)
            if not mod:
                continue
            if isinstance(raw_val, str):
                sha = _normalize_sha256(raw_val)
            elif isinstance(raw_val, dict):
                sha = _normalize_sha256(raw_val.get('sha256', ''))
            else:
                sha = ''
            if sha:
                result[mod] = sha

    for nested_key in ('aot_modules', 'modules', 'module_hashes', 'hashes'):
        nested = data.get(nested_key)
        if isinstance(nested, dict):
            collect_mapping(nested)

    if isinstance(data.get('files'), list):
        for item in data['files']:
            if not isinstance(item, dict):
                continue
            src = item.get('source') or item.get('name') or ''
            sha = _normalize_sha256(item.get('sha256', ''))
            if isinstance(src, str) and src and sha:
                result[_normalize_module_name(src)] = sha

    legacy_sha = _normalize_sha256(data.get('aot_assembly_sha256', ''))
    if legacy_sha and 'DemoLogic' not in result:
        result['DemoLogic'] = legacy_sha

    if not result:
        # Support flat { "GodotSharp": "<64-hex>", ... } while skipping metadata hash fields.
        metadata_keys = {
            'aot_assembly_sha256', 'calli_sha256', 'wasm_sha256', 'wasm_br_sha256',
            'godotsharp_sha256', 'corelib_wasm_sha256', 'base_sha256', 'manifest_sha256',
        }
        collect_mapping({k: v for k, v in data.items() if k not in metadata_keys})

    return result


def _collect_aot_module_hashes(args) -> dict[str, str]:
    hashes: dict[str, str] = {}

    for input_dir in args.aot_input_dir or []:
        directory = Path(input_dir)
        if not directory.is_dir():
            raise FileNotFoundError(f'--aot-input-dir does not exist: {directory}')
        for dll_path in sorted(directory.iterdir()):
            if not dll_path.is_file():
                continue
            if dll_path.name.endswith('.dll') or dll_path.name.endswith('.dll.bytes'):
                mod = _normalize_module_name(dll_path.name)
                if mod:
                    hashes[mod] = hashlib.sha256(dll_path.read_bytes()).hexdigest()

    json_candidates: list[Path] = []
    if args.aot_hashes:
        json_candidates.append(Path(args.aot_hashes))
    elif os.environ.get('LEANCLR_GODOT_AOT_HASHES'):
        json_candidates.append(Path(os.environ['LEANCLR_GODOT_AOT_HASHES']))

    aot_dir_raw = args.aot_dir or os.environ.get('LEANCLR_GODOT_AOT_DIR')
    if aot_dir_raw and not json_candidates:
        aot_dir = Path(aot_dir_raw)
        for candidate in (
            aot_dir / 'aot-hashes.json',
            aot_dir / 'aot_module_hashes.json',
            aot_dir / 'aot-manifest.json',
            aot_dir.parent / 'aot-manifest.json',
        ):
            if candidate.is_file():
                json_candidates.append(candidate)
                break

    for candidate in json_candidates:
        if not candidate.is_file():
            raise FileNotFoundError(f'AOT hashes manifest not found: {candidate}')
        hashes.update(_load_hashes_from_json(candidate))

    demo_logic = ROOT / 'build/m1/managed/DemoLogic/bin/Release/net10.0/DemoLogic.dll'
    if not hashes and demo_logic.is_file():
        hashes['DemoLogic'] = hashlib.sha256(demo_logic.read_bytes()).hexdigest()

    return hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--aot-hashes', type=Path, default=None,
                        help='Optional JSON file mapping AOT module names to SHA-256 digests')
    parser.add_argument('--aot-dir', type=Path, default=None,
                        help='Optional LeanAOT C++ output directory to auto-discover aot-hashes.json / aot-manifest.json')
    parser.add_argument('--aot-input-dir', type=Path, action='append', default=[],
                        help='Optional directory containing .dll / .dll.bytes AOT inputs to hash')
    args = parser.parse_args()

    godot = ROOT / 'extern/godot'
    module = godot / 'modules/mono'
    patches = ROOT / 'godot_patches/m1'
    for name in ['leanclr_backend.h', 'leanclr_backend.cpp']:
        shutil.copyfile(patches / name, module / name)

    cache = (module / 'mono_gd/gd_mono_cache.h').read_text(encoding='utf-8')
    fields = re.findall(r'\tFunc\w+ (\w+);', cache)
    assert len(fields) == 37
    managed = (module / 'glue/GodotSharp/GodotSharp/Core/Bridge/ManagedCallbacks.cs').read_text(encoding='utf-8')
    lines = ['bool bind_callbacks(LeanclrModuleDef *module, GDMonoCache::ManagedCallbacks &callbacks) {']
    for index, field in enumerate(fields):
        signature = re.search(r'public delegate\* unmanaged<(.*?)> ' + field + r';', managed).group(1)
        depth = 0
        count = 0
        for char in signature:
            if char == '<':
                depth += 1
            elif char == '>':
                depth -= 1
            elif char == ',' and depth == 0:
                count += 1
        cls, method = field.split('_', 1)
        namespace = 'Godot.Bridge' if cls in ['ScriptManagerBridge', 'CSharpInstanceBridge', 'GCHandleBridge'] else 'Godot'
        lines.append(f' if (!bind({index}, module, "{namespace}.{cls}", "{method}", {count})) return false;')
        lines.append(f' callbacks.{field} = Callback<{index}, decltype(callbacks.{field})>::invoke;')
    lines += [' return true;', '}']
    (module / 'leanclr_backend_callbacks.inc').write_text('\n'.join(lines) + '\n', encoding='utf-8')

    gdmono = module / 'mono_gd/gd_mono.cpp'
    text = gdmono.read_text(encoding='utf-8')
    if 'leanclr_godot::initialize()' not in text:
        text = '#ifdef LEANCLR_GODOT\n#include "../leanclr_backend.h"\n#endif\n' + text
        text = text.replace('bool GDMono::should_initialize() {', '''bool GDMono::should_initialize() {
#ifdef LEANCLR_GODOT
 return true; // This is a dedicated LeanCLR publication template.
#endif''')
        text = text.replace('void GDMono::initialize() {', '''void GDMono::initialize() {
#ifdef LEANCLR_GODOT
 runtime_initialized = leanclr_godot::initialize();
 initialized = runtime_initialized;
 ERR_FAIL_COND_MSG(!initialized, "LeanCLR publication backend failed to initialize.");
 return;
#endif''')
        text = text.replace('GDMono::~GDMono() {', '''GDMono::~GDMono() {
#ifdef LEANCLR_GODOT
 leanclr_godot::shutdown();
#endif''')
        gdmono.write_text(text, encoding='utf-8', newline='\n')
    text = gdmono.read_text(encoding='utf-8').replace('OS::get_singleton()->has_feature("leanclr")', 'true').replace('ProjectSettings::get_singleton()->has_custom_feature("leanclr")', 'true')
    gdmono.write_text(text, encoding='utf-8', newline='\n')

    scsub = module / 'SCsub'
    text = scsub.read_text(encoding='utf-8')
    if 'LEANCLR_GODOT_RUNTIME' in text:
        text = text.split('\n# Publication-only backend;')[0]
    if 'LEANCLR_GODOT_RUNTIME' not in text:
        text += '''
# Publication-only backend; editor builds retain the official .NET host.
import os
leanclr_runtime = os.environ.get("LEANCLR_GODOT_RUNTIME")
if leanclr_runtime and not env.editor_build:
    env_mono.Append(CPPDEFINES=["LEANCLR_GODOT", "LEANCLR_STATIC"])
    env_mono.Append(CPPPATH=[os.path.join(os.environ["LEANCLR_GODOT_SOURCE"], "src/runtime/public")])
    if env["platform"] == "windows":
        env.Append(LIBS=[env.File(os.path.join(leanclr_runtime, "Release/leanclr-godot-calli.lib")),
                        env.File(os.path.join(leanclr_runtime, "runtime/Release/leanclr.lib"))])
        env.Append(LINKFLAGS=["bcrypt.lib"])
    else:
        env.Append(LIBS=[env.File(os.path.join(leanclr_runtime, "libleanclr-godot-calli.a")),
                        env.File(os.path.join(leanclr_runtime, "runtime/libleanclr.a"))])
'''
        scsub.write_text(text, encoding='utf-8', newline='\n')

    aot_hashes = _collect_aot_module_hashes(args)
    lock = json.loads((ROOT / 'dependencies.json').read_text(encoding='utf-8'))
    contract = [
        lock['godot']['commit'],
        lock['leanclr']['commit'],
        hashlib.sha256((ROOT / 'build/m1/managed/GodotSharp/bin/Release/net10.0/GodotSharp.dll').read_bytes()).hexdigest(),
        lock['corelib']['native_sha256'],
        lock['corelib']['wasm_sha256'],
        hashlib.sha256((ROOT / 'build/m1/calli/calli_bridges.json').read_bytes()).hexdigest(),
    ]
    demo_logic_hash = aot_hashes.get('DemoLogic', '')
    if not demo_logic_hash:
        demo_logic_path = ROOT / 'build/m1/managed/DemoLogic/bin/Release/net10.0/DemoLogic.dll'
        if demo_logic_path.is_file():
            demo_logic_hash = hashlib.sha256(demo_logic_path.read_bytes()).hexdigest()

    hash_entries = []
    for mod_name in sorted(aot_hashes):
        hash_entries.append(f'  {{{json.dumps(mod_name)}, {json.dumps(aot_hashes[mod_name])}}},')
    hash_entries.append('  {nullptr, nullptr},')
    hash_table_body = '\n'.join(hash_entries)

    registry = ROOT / 'build/m1/calli/modules.cpp'
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_text(
        '// Generated registry; no runtime object layout is consumed by the host.\n'
        '#include <cstdint>\n'
        '#include <cstring>\n\n'
        'extern "C" const char* leanclr_godot_contract(unsigned index) {\n'
        ' static const char* values[] = {' + ','.join(json.dumps(value) for value in contract) + '};\n'
        ' return index < 6 ? values[index] : "";\n'
        '}\n\n'
        'extern "C" const char* leanclr_godot_aot_assembly_sha256() {\n'
        '#ifdef LEANCLR_GODOT_GAMEPLAY_AOT\n'
        f' return {json.dumps(demo_logic_hash)};\n'
        '#else\n'
        ' return "";\n'
        '#endif\n'
        '}\n\n'
        '#ifndef LEANCLR_GODOT_EXTERNAL_AOT_HASHES\n'
        '#ifdef LEANCLR_GODOT_GAMEPLAY_AOT\n'
        'extern "C" const char* leanclr_godot_aot_expected_sha256(const char* module_name) {\n'
        ' if (!module_name || !*module_name) {\n'
        '  return nullptr;\n'
        ' }\n'
        ' struct AotModuleHashEntry {\n'
        '  const char* name;\n'
        '  const char* sha256;\n'
        ' };\n'
        ' static const AotModuleHashEntry entries[] = {\n'
        f'{hash_table_body}\n'
        ' };\n'
        ' for (const AotModuleHashEntry* it = entries; it->name != nullptr; ++it) {\n'
        '  if (std::strcmp(it->name, module_name) == 0) {\n'
        '   return it->sha256;\n'
        '  }\n'
        ' }\n'
        ' return nullptr;\n'
        '}\n'
        '#else\n'
        '#if defined(__GNUC__) || defined(__clang__)\n'
        '__attribute__((weak))\n'
        '#endif\n'
        'extern "C" const char* leanclr_godot_aot_expected_sha256(const char*) {\n'
        ' return nullptr;\n'
        '}\n'
        '#endif\n'
        '#endif\n',
        encoding='utf-8',
    )
    print(f'Prepared M1 backend, {len(fields)} typed reverse callbacks, and {len(aot_hashes)} AOT module SHA-256 entries')


if __name__ == '__main__':
    main()
