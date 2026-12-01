"""Launch a measured F5 baseline on the approved ECS working snapshot."""
import argparse
import asyncio
from contextlib import closing, redirect_stderr, redirect_stdout
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import perf_counter
from traceback import extract_tb
from urllib.parse import urlsplit

BASE = Path('/opt/amrag')
RUN = BASE / 'evaluation/f5-dev20-20261121-runtime-r1'
SNAPSHOT = BASE / 'evaluation/f5-dev20-20261121-r1'
REFERENCE = BASE / 'evaluation/router-dev200-20261117-r3/source_fingerprint.json'
CHROMA_COPY = RUN / 'baseline-working/chroma'
REFERENCE_DB = SNAPSHOT / 'local.db'
RECEIPT_DIR = RUN / 'live-baseline-r2'
PRODUCT_SHA = 'f837ecb3f362ddb88fd90b51e0f8f5c4963e701608ff66ea98476630ac2aa3c0'
SNAPSHOT_SHA = 'e8f7f0e6b67cc28b184fb7e2033281312228d8f569c422668154282e060ffa52'
ROUTER_SHA = '2249a19d6006ce10bbf944dc2c92d41361bca0d64300492dec62ecb12ac9541a'
PRODUCTION_DB = BASE / 'backend/local.db'
SILICON = 'https://api.siliconflow.cn'
QWEN = 'Qwen/Qwen3.5-4B'
GLM = 'zai-org/GLM-5.3-Flash'
EMBEDDING = 'BAAI/bge-m3'
RERANK = 'BAAI/bge-reranker-v2-m3'
JUDGE = 'gpt-6-luna'
MODEL_SCOPE = {QWEN: 'LLM', GLM: 'LLM', EMBEDDING: 'EMBEDDING', RERANK: 'RERANK'}
ENDPOINTS = {QWEN: '/v1/chat/completions', GLM: '/v1/chat/completions',
             EMBEDDING: '/v1/embeddings', RERANK: '/v1/rerank'}
VALUES = {'default_llm_model', 'default_embedding_model', 'default_vlm_model',
          'max_concurrency', 'chunk_size', 'chunk_overlap', 'max_chat_history_rounds'}


def digest(raw):
    return sha256(raw).hexdigest()


def file_json(path):
    return json.loads(path.read_bytes())


def measure_inputs():
    from dotenv import dotenv_values
    assert all(p.resolve() == p for p in (RUN, SNAPSHOT, PRODUCTION_DB, REFERENCE, REFERENCE_DB, CHROMA_COPY))
    assert digest((SNAPSHOT / 'snapshot-ready.json').read_bytes()) == SNAPSHOT_SHA
    assert digest((RUN / 'product-source.json').read_bytes()) == PRODUCT_SHA
    router_file = RUN / 'approved-router.env'
    assert digest(router_file.read_bytes()) == ROUTER_SHA
    router = dict(dotenv_values(router_file, interpolate=False))
    assert router['RAG_MODEL_ROUTER_MODE'] == 'DYNAMIC'
    assert router['RAG_MODEL_ROUTER_SELECTION_POLICY'] == 'RISK_E'
    assert router['RAG_MODEL_ROUTER_THRESHOLD'] == '0.45'
    assert router['RAG_ROUTER_EXPENSIVE_ENABLE_THINKING'] == 'false'
    reference = file_json(REFERENCE)
    request = dict(reference['config_body'], stream=True)
    assert request['mode'] == 'chat' and request['search_mode'] == 'hybrid'
    assert request['top_k'] == 50 and request['rerank_enabled'] is True and request['rerank_top_k'] == 20
    assert request['web_search_enabled'] is False and request['use_rewrite'] is True
    scope = reference['scope_ids']
    cases = file_json(SNAPSHOT / 'selected-runtime-questions.json')
    assert len(scope) == len(set(scope)) == 10
    assert len(cases) == len({row['item_id'] for row in cases}) == 20
    with closing(sqlite3.connect(REFERENCE_DB.as_uri()+'?mode=ro&immutable=1',uri=True)) as working:
        embed_ids = [m for m, in working.execute('select distinct embedding_model from knowledge_bases')]
    assert len(embed_ids) == 1 and embed_ids[0]
    model_ids = {
        QWEN: router['RAG_ROUTER_CHEAP_MODEL_ID'],
        GLM: router['RAG_ROUTER_EXPENSIVE_MODEL_ID'],
        EMBEDDING: embed_ids[0],
        RERANK: request['rerank_model_id'],
    }
    assert request['model_id'] == model_ids[QWEN]
    bindings, auth, aliases = [], {}, {}
    with closing(sqlite3.connect(PRODUCTION_DB.as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        db.row_factory = sqlite3.Row
        for model, wanted_type in MODEL_SCOPE.items():
            row = db.execute('select id,name,model_type,base_url,api_key,model_name,context_length,is_active '
                            'from custom_models where id=?',(model_ids[model],)).fetchone()
            assert row and row['model_name'] == model and row['model_type'].upper() == wanted_type
            assert row['is_active'] == 1 and row['base_url'].rstrip('/') == SILICON+'/v1'
            assert row['api_key'] and '\r' not in row['api_key'] and '\n' not in row['api_key']
            auth[model] = 'Bearer '+row['api_key']
            alias = 'f5-scope-'+digest(row['id'].encode())[:24]
            aliases[model] = 'Bearer '+alias
            bindings.append(dict(row, api_key=alias, model_type=wanted_type.lower(), is_active=True))
        stored = db.execute('select data from system_settings').fetchall()
        assert len(stored)==1
        runtime = json.loads(stored[0][0])
        if 'values' in runtime:
            assert runtime['schema_version']==1 and type(runtime['revision']) is int
            runtime = runtime['values']
        assert set(runtime)<=VALUES
        if runtime.get('default_vlm_model'):
            # Preserve the runtime reference without importing a real VLM key.
            row = db.execute('select id,name,model_type,base_url,model_name,context_length,is_active '
                             'from custom_models where id=?',(runtime['default_vlm_model'],)).fetchone()
            assert row and row['model_type'].upper()=='VLM' and row['is_active']==1
            bindings.append(dict(row,api_key='f5-disabled-vlm-'+digest(row['id'].encode())[:16],
                                 model_type='vlm',is_active=True))
    return router_file,router,request,scope,cases,bindings,runtime,aliases,auth


def approved_wire(aliases, authorizations):
    from f5_provider_receipts import Rates, ReceiptLedger, RouteBinding
    from f5_wire_transport import MeteredWire
    reviewed = [
        RouteBinding(QWEN, SILICON+ENDPOINTS[QWEN], 'api.siliconflow.cn','qwen'),
        RouteBinding(GLM, SILICON+ENDPOINTS[GLM], 'api.siliconflow.cn','glm',Rates('0.80','2.80')),
        RouteBinding(EMBEDDING, SILICON+ENDPOINTS[EMBEDDING], 'api.siliconflow.cn','free'),
        RouteBinding(RERANK, SILICON+ENDPOINTS[RERANK], 'api.siliconflow.cn','free'),
        # Pin the same experiment-wide billing authority for later direct Judge.
        RouteBinding(JUDGE,'https://api.openai.com/v1/responses','api.openai.com','gpt_judge',Rates('0.50','1.00')),
    ]
    ledger = ReceiptLedger(RUN/'f5-billing-receipts.sqlite3',bindings=reviewed)
    class InMemoryCredentials(MeteredWire):
        def authorize(self,request,model):
            binding = ledger.bindings[model]
            assert model in aliases and request.method=='POST' and str(request.url)==binding.endpoint
            assert request.headers.get('authorization')==aliases[model]
            if model == GLM:
                # SiliconFlow max_tokens alone does not bound reasoning output.
                assert json.loads(request.content).get('enable_thinking') is False
            original_encoding = request.headers.get('accept-encoding')
            request.headers['accept-encoding'] = 'identity'
            request.headers['authorization']=authorizations[model]
            return original_encoding

        def restore_headers(self,request,model,original_encoding):
            request.headers['authorization']=aliases[model]
            if original_encoding is None:
                request.headers.pop('accept-encoding',None)
            else:
                request.headers['accept-encoding']=original_encoding

        def send(self,send_callable,request,*,model,**options):
            original_encoding = self.authorize(request,model)
            try:
                return super().send(send_callable,request,model=model,**options)
            finally:
                self.restore_headers(request,model,original_encoding)

        async def asend(self,send_callable,request,*,model,**options):
            original_encoding = self.authorize(request,model)
            try:
                return await super().asend(send_callable,request,model=model,**options)
            finally:
                self.restore_headers(request,model,original_encoding)

    return InMemoryCredentials(ledger, authorizations=authorizations,
        input_bounds={QWEN:1_048_576,GLM:1_048_576,EMBEDDING:65_536,RERANK:524_288},
        embedding_limits={EMBEDDING:{'max_batch':8,'max_utf8_bytes':65536}},
        rerank_limits={RERANK:{'max_documents':64,'max_utf8_bytes':524288}})


async def execute(directory, inputs):
    tools_root = RUN / 'host-tools-live-r2'
    assert Path(__file__).resolve().parent == tools_root and tools_root.resolve() == tools_root
    sys.path.insert(0, str(tools_root))
    from f5_isolated_host import create_host
    router_file,router,request,scope,cases,bindings,runtime,aliases,auth=inputs
    wire=approved_wire(aliases,auth)
    host=create_host(RUN/'source', SNAPSHOT, directory/'local.db', router_file, router, request,
        model_bindings=bindings, runtime_values=runtime, runtime_chroma_dir=CHROMA_COPY,
        mode='LIVE_METERED', metered_wire=wire,
        source_manifest_path=RUN/'product-source.json',expected_source_manifest_sha256=PRODUCT_SHA)
    try:
        await run_cases(directory, host, cases, scope)
    finally:
        await host.aclose()
        with (directory/'final-ledger.json').open('x',encoding='utf-8') as receipt:
            json.dump(wire.ledger.snapshot(),receipt,default=str,sort_keys=True)
            receipt.write('\n')


async def run_cases(directory, host, cases, scope):
    for index, case in enumerate(cases,1):
        started=perf_counter()
        result=await host.request_case(case['item_id'],'BASELINE',case['question'],scope)
        result['end_to_end_seconds']=perf_counter()-started
        reached = {urlsplit(row['endpoint']).path for row in result.get('observations',{}).get('provider',[])
                   if row.get('status') == 'METERED_RESPONSE' and 200 <= row.get('http_status',0) < 300}
        result['successful_provider_paths'] = sorted(reached)
        with (directory/f'{index:02}-case.json').open('x',encoding='utf-8') as receipt:
            json.dump(result,receipt,ensure_ascii=False,default=str)
            receipt.write('\n')
        with (directory/'summary.jsonl').open('a',encoding='utf-8') as log:
            log.write(json.dumps({'index':index,'status':result['status'],
                                  'external_calls':result.get('actual_external_calls'),
                                  'elapsed_seconds':result['end_to_end_seconds']})+'\n')
        if index==1 and (result['status']!='RETURNED' or not result.get('actual_external_calls')
                        or not {'/v1/embeddings','/v1/rerank','/v1/chat/completions'}<=reached):
            raise RuntimeError('first dev case did not complete at the metered live boundary')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--run-live',action='store_true')
    args=parser.parse_args()
    inputs=measure_inputs()
    if not args.run_live:
        print(json.dumps({'state':'BASELINE_LAUNCH_INPUTS_VERIFIED','captured_cases':20,
                          'kb_scope':10,'configured_model_count':len(inputs[5]),'actual_model_calls':0}))
        return 0
    os.umask(0o077)
    directory=RECEIPT_DIR
    directory.mkdir()
    with (directory/'product.stdout.log').open('x',encoding='utf-8') as out, \
            (directory/'product.stderr.log').open('x',encoding='utf-8') as err:
        try:
            with redirect_stdout(out),redirect_stderr(err):
                asyncio.run(execute(directory,inputs))
        except Exception as error:
            stack = [{'file': Path(frame.filename).name, 'line': frame.lineno, 'function': frame.name}
                     for frame in extract_tb(error.__traceback__)]
            with (directory/'failure-type.json').open('x',encoding='utf-8') as failure:
                json.dump({'error_type':type(error).__name__,'stack':stack},failure)
            raise
    print(json.dumps({'state':'BASELINE_RECEIPTS_WRITTEN','path':str(directory)}))
    return 0


if __name__=='__main__':
    try:
        sys.exit(main())
    except Exception as error:
        # Project errors may contain binding/request information. Shell summary
        # exposes type only; restricted run receipts are reviewed in place.
        print(json.dumps({'state':'FAILED_CLOSED','error_type':type(error).__name__}))
        sys.exit(1)
