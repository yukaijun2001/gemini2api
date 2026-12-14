"""Real playground submission logic with a synthetic DOM and offline HTTP/SSE failures."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(not NODE, reason="Node required for panel tests")
ROOT = Path(__file__).resolve().parents[2]


def run_case(mode):
    source = (ROOT / "static/app/app.js").read_text()
    names = [
        "_pgThinkingEffort",
        "_pgBuildChatRequest",
        "_pgClassifyChunk",
        "_pgFormatStreamError",
        "_pgStreamOutcome",
        "_pgErrorSpan",
        "sendPlaygroundRequest",
    ]
    js = "\n".join(re.search(rf"^(?:async )?function {name}\(.*?\n\}}", source, re.M | re.S).group() for name in names)
    stub = r"""
const scenario = process.argv[1];
const _PG_ERR_MAX=500;
const model='gemini-4-hydrogen';
const draft='  你能为我做什么  ';
const element = (extra={})=>({value:'', classList:{add(){}, remove(){}}, children:[], appendChild(n){this.children.push(n);},
  querySelector(){return bubble},...extra});
let inputListener;
const bubble=element(), field=element({value:draft,addEventListener:(_,fn)=>inputListener=fn,
  removeEventListener:()=>inputListener=undefined}), sel=element({value:model,dataset:{}});
const elements={'pg-chat':element({querySelector:()=>null}),'pg-model':sel,'pg-message':field,
 'pg-send':element(), 'pg-thinking-level':element({value:'medium'})};
const document={getElementById:id=>elements[id],createElement:()=>element()};
const t=k=>k, escapeHtml=String, _pgRenderContent=String, _pgMaybeImageGenerationIntent=()=>false;
const localStorage={getItem:()=>null}, _pgClearGeneratingState=()=>{}, _pgSetSendBusy=()=>{},
 _renderPgImagePreview=()=>{}, _pgFormatPlaygroundError=()=> 'other', showToast=()=>{};
let _pgConversationId='first', _pgMessages=[{role:'assistant',content:'old'}];
let _pgImages=[{dataUrl:'data:image/png;base64,ABCD',name:'first.png'}];
const calls=[];
async function fetch(url,init){
  calls.push(JSON.parse(init.body));
  if(scenario==='newText') field.value='my next question';
  if(scenario==='editedEmpty') inputListener?.();
  if(scenario==='newImage') _pgImages=[{name:'second.png'}];
  if(scenario==='newChat'){_pgConversationId='second';_pgMessages=[{role:'user',content:'different'}];}
  const code=({other:'context_length_exceeded',thinking:'thinking_level_unavailable',
    timeout:'timeout_error',notReady:'browser_not_ready',streamNotReady:'browser_not_ready'})[scenario]||'model_unavailable';
  const status=scenario==='incorrectStatus'?500:code==='browser_not_ready'||scenario==='timeout'?504:422;
  const error={code, message:'browser-worker HTTP 422: model_unavailable: INTERNAL_DETAIL'};
  if(['stream','partial','streamNotReady'].includes(scenario)){
    const frames=[];
    if(scenario==='partial') frames.push({choices:[{delta:{content:'part'}}]});
    frames.push({error:{...error,code:status,reason:code}});
    const bytes=new TextEncoder().encode(frames.map(o=>'data: '+JSON.stringify(o)+'\n\n').join('')+'data: [DONE]\n\n');
    let sent=false;const reader={read:async()=>sent?{done:true}:(sent=true,{value:bytes,done:false})};
    return {ok:true,body:{getReader:()=>reader}};
  }
  return {ok:false,status,json:async()=>({error})};
}
"""
    test = """
    sendPlaygroundRequest().then(()=>console.log(JSON.stringify({
        calls, model:sel.value, draft:field.value, pictures:_pgImages.map(i=>i.name), messages:_pgMessages,
        error:[bubble.innerHTML,bubble.textContent,...bubble.children.map(c=>c.textContent)].join(' ')
    })));
    """
    out = subprocess.run([NODE, "-e", stub + js + test, mode], text=True, capture_output=True, timeout=8)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize(
    "mode",
    [
        "model",
        "thinking",
        "stream",
        "newText",
        "newImage",
        "newChat",
        "other",
        "incorrectStatus",
        "partial",
        "notReady",
        "timeout",
        "streamNotReady",
        "editedEmpty",
    ],
)
def test_selection_failure_restores_only_unsubmitted_untouched_drafts(mode):
    state = run_case(mode)
    assert len(state["calls"]) == 1
    first = state["calls"][0]
    assert first["model"] == state["model"] == "gemini-4-hydrogen" and first["reasoning_effort"] == "medium"
    if mode in ("model", "thinking", "stream", "notReady", "streamNotReady"):
        assert state["draft"] == "  你能为我做什么  " and state["pictures"] == ["first.png"]
        assert "INTERNAL_DETAIL" not in state["error"]
        expected = {
            "thinking": "thinkingLevelUnavailable",
            "notReady": "browserNotReady",
            "streamNotReady": "browserNotReady",
        }
        assert expected.get(mode, "modelUnavailable") in state["error"]
    elif mode == "newText":
        assert state["draft"] == "my next question" and state["pictures"] == []
    elif mode == "newImage":
        assert state["draft"] == "" and state["pictures"] == ["second.png"]
    else:
        assert state["draft"] == "" and not state["pictures"]
    if mode == "newChat":
        assert state["messages"] == [{"role": "user", "content": "different"}]
    elif mode == "partial":
        assert state["messages"][-1] == {"role": "assistant", "content": "part"}
    else:
        assert state["messages"] == [{"role": "assistant", "content": "old"}]
