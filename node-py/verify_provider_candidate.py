#!/usr/bin/env python3
"""Verify candidate bytes and interpreter; never mint registered owner authority."""
import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from livestack_node.provider_installation import verify_files, verify_runtime_tree


def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()


def verify(root):
    root=Path(root)
    if not root.is_absolute() or root.resolve()!=root or not root.is_dir():raise ValueError('canonical_candidate_root_required')
    app=root.parent.name
    if app not in ('polytts','polyasr'):raise ValueError('candidate_owner_app_required')
    env=json.loads((root/'environment-manifest.json').read_bytes())
    if Path(env['root'])!=root/'venv' or Path(sys.prefix)!=root/'venv':raise ValueError('candidate_interpreter_root_required')
    verify_files(env['root'],env['files']);verify_runtime_tree(env['runtimeTree'])
    if Path(sys.executable).resolve()!=Path(env['pythonExecutable']).resolve() or sha(Path(sys.executable).resolve())!=env['pythonSha256']:
        raise ValueError('candidate_interpreter_digest_required')
    regular=set();links={}
    for directory,names,files in os.walk(env['root'],followlinks=False):
        for name in names+files:
            path=Path(directory)/name;relative=str(path.relative_to(env['root']))
            if path.is_symlink():
                if relative.startswith('bin/python') and path.resolve()==Path(sys.executable).resolve():continue
                if not path.resolve().is_relative_to(Path(env['root'])):raise ValueError('candidate_external_alias')
                links[relative]=os.readlink(path)
            elif path.is_file():regular.add(relative)
    if regular!={r['path'] for r in env['files']} or links!={r['path']:r['target'] for r in env['links']}:
        raise ValueError('candidate_environment_inventory_mismatch')
    source=json.loads((root/'source-manifest.json').read_bytes())
    components=source['components']
    canonical=json.dumps(components,sort_keys=True,separators=(',',':')).encode()
    if hashlib.sha256(canonical).hexdigest()!=source['sourceDigest']:raise ValueError('candidate_source_identity_mismatch')
    for owner,component in components.items():verify_files(root/'source'/owner,[{**r,'bytes':r['sizeBytes']} for r in component['files']])
    adapter=root/'adapter-source'/app
    manifest=json.loads((adapter/'adapter.json').read_bytes())
    verify_files(adapter,[{**r,'bytes':r['size']} for r in manifest['files']])
    sdk=json.loads((adapter/'ops/ZZOPS_PROVIDER.lock').read_bytes())
    framework=json.loads((adapter/'ops/LIVESTACK_PROVIDER.lock').read_bytes())
    if manifest['app']!=app or manifest['revision']!=components[app]['revision'] or framework['revision']!=components['livestack']['revision']:
        raise ValueError('candidate_source_pin_matrix_mismatch')
    return {'kind':'provider-installation-candidate-description','version':1,'app':app,'installationId':root.name,'root':str(root),
            'sourceDigest':source['sourceDigest'],'sourceManifestSha256':sha(root/'source-manifest.json'),
            'environmentManifestSha256':sha(root/'environment-manifest.json'),'adapterManifestSha256':sha(adapter/'adapter.json'),
            'sourceRevision':manifest['revision'],'sdkRevision':sdk['revision'],'frameworkRevision':framework['revision'],
            'declaredBytesVerified':True,'interpreterIdentityVerified':True,'operatorConfigurationExists':(root/'owner.json').exists(),
            'registeredInstallationVerified':False,'providerQualified':False,'activated':False}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--root',required=True);args=parser.parse_args()
    receipt=verify(args.root);target=Path(args.root)/'candidate-description.json'
    with target.open('x') as output:json.dump(receipt,output,indent=2);output.write('\n')
    print(json.dumps(receipt))


if __name__=='__main__':main()
