"use strict";
// A user-owned, editable record, not a server signature or an authorization token.
const SCM_EXPORT = (() => {
  const fail = () => { throw new Error("export_contract_invalid"); };
  const obj = value => value && typeof value === "object" && !Array.isArray(value) ? value : fail();
  const str = (value, max = 20000) => typeof value === "string" && value.length <= max ? value : fail();
  const list = (value, max) => Array.isArray(value) && value.length <= max ? value : fail();
  const choice = (value, values) => values.includes(value) ? value : fail();
  const nullable = value => value == null ? null : str(value, 160);
  function span(value) {
    list(value, 2);
    if (value.length !== 2 || value.some(n => !Number.isSafeInteger(n) || n < 0) || value[1] <= value[0]) fail();
    return [value[0], value[1]];
  }
  async function reference(value) {
    obj(value);
    const url = new URL(str(value.url, 2048));
    if (url.protocol !== "https:" || url.hostname !== "learn.microsoft.com" || url.username || url.password || url.port) fail();
    const text = str(value.text), digest = str(value.text_sha256, 64);
    if (!/^[a-f0-9]{64}$/.test(digest)) fail();
    const actual = Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text))),
      byte => byte.toString(16).padStart(2, "0")).join("");
    if (actual !== digest) fail();
    return {id:str(value.id, 160), chunk_id:str(value.chunk_id, 80), title:str(value.title, 500),
      section:str(value.section, 500), text, url:url.href, text_sha256:digest,
      raw_html_spans:list(value.raw_html_spans, 200).map(span)};
  }
  async function build(request, response) {
    obj(request); obj(response);
    if (list(response.external_actions, 0).length || response.human_expert_approved !== false ||
        response.human_approved === true || response.semantic_correctness_verified === true) fail();
    const refs = await Promise.all(list(response.references, 4).map(reference));
    const sources = new Map(refs.map(r => [r.id, r]));
    if (sources.size !== refs.length || new Set(refs.map(r => r.chunk_id)).size !== refs.length) fail();
    const slots = list(response.evidence_slots || [], 4).map(s => ({
      evidence_id:choice(s.evidence_id, ["E1","E2","E3","E4"]), source_id:str(s.source_id,160)}));
    if (new Set(slots.map(s => s.evidence_id)).size !== slots.length ||
        new Set(slots.map(s => s.source_id)).size !== slots.length ||
        slots.some((s, index) => s.evidence_id !== "E" + (index + 1) || !sources.has(s.source_id))) fail();
    const points = list(response.explanation_points || [], 4).map((p, index) => {
      obj(p);
      if (p.point_id !== "C" + (index + 1)) fail();
      const cites = list(p.citations, 2).map(c => {
        obj(c);
        const source = sources.get(c.source_id), quote = str(c.quote, 240), at = span(c.span);
        // Python offsets are Unicode code points, not JavaScript UTF-16 units.
        if (!source || source.chunk_id !== c.chunk_id || !quote ||
            !slots.some(s => s.evidence_id === c.evidence_id && s.source_id === source.id) ||
            Array.from(source.text).slice(at[0], at[1]).join("") !== quote ||
            source.text.indexOf(quote) !== source.text.lastIndexOf(quote) ||
            Array.from(source.text.slice(0, source.text.indexOf(quote))).length !== at[0]) fail();
        return {evidence_id:c.evidence_id, source_id:source.id, chunk_id:source.chunk_id, quote, span:at};
      });
      if (!cites.length || new Set(cites.map(c => c.quote)).size !== cites.length) fail();
      return {point_id:p.point_id, text:str(p.text, 240), citations:cites};
    });
    const kind = response.answer_kind == null ? null : choice(response.answer_kind,
      ["source_quotes","fixed_template","ai_explanation_draft","ai_partial_draft","ai_evidence_draft","ai_partial_evidence_draft","clarification","ai_limited_draft"]);
    const origin = choice(response.answer_origin,
      ["scope_policy","source_quotes","fixed_template","generated_draft","verified_replay","extracted_evidence","clarification"]);
    if (["ai_explanation_draft","ai_partial_draft","ai_evidence_draft","ai_partial_evidence_draft","ai_limited_draft"].includes(kind) !== Boolean(points.length) ||
        (points.length && !["generated_draft","verified_replay","extracted_evidence"].includes(origin))) fail();
    const status = choice(response.status, ["answered","insufficient_context","clarification_required","blocked","inspection_unavailable"]);
    const requested = choice(request.presentation || "auto", ["auto","source_quotes","template"]);
    const called = choice(response.model_called, [true,false,null]);
    const free = choice(response.free_generation, [true,false]);
    if (kind === "clarification") {
      const prompts = {live_inventory:"請提供可用的實際庫存資料；此系統沒有連接即時ERP。",reservation_state:"請補充要確認的作業情境與預留狀態。",warehouse_mode:"目前使用基本倉儲還是WMS？",product_version:"請補充適用的產品版本或功能設定。",contract_terms:"請補充可供判讀的合約條件或公司規定。",other_evidence:"請補充適用文件、公司作業流程或需要確認的問題前提。"};
      const missing = list(response.missing_information,3);
      const questions = missing.map(code => prompts[code] || fail());
      if (!missing.length || new Set(missing).size !== missing.length || status !== "clarification_required" ||
          origin !== "clarification" || free || ![true,false].includes(called) || points.length ||
          response.reason !== "model_evidence_insufficient" || response.explanation_status !== "model_insufficient_evidence" ||
          response.explanation_error != null || JSON.stringify(response.clarifying_questions) !== JSON.stringify(questions) ||
          response.answer !== "目前找到的文件不足以確認完整答案。\n\n"+questions.join("\n") ||
          slots.length !== refs.length || slots.some((s,i) => s.source_id !== refs[i].id)) fail();
    } else if (kind === "ai_limited_draft") {
      const prompts = {live_inventory:"請提供可用的實際庫存資料；此系統沒有連接即時ERP。",reservation_state:"請補充要確認的作業情境與預留狀態。",warehouse_mode:"目前使用基本倉儲還是WMS？",product_version:"請補充適用的產品版本或功能設定。",contract_terms:"請補充可供判讀的合約條件或公司規定。",other_evidence:"請補充適用文件、公司作業流程或需要確認的問題前提。"};
      const missing=list(response.missing_information,3), questions=missing.map(code=>prompts[code] || fail());
      if (!missing.length || new Set(missing).size!==missing.length || status!=="clarification_required" ||
          origin!=="extracted_evidence" || free || called!==true || requested!=="auto" || !refs.length ||
          response.reason!=="cited_ai_limited_draft" || response.explanation_status!=="model_checked_limited" ||
          response.explanation_error!=null || JSON.stringify(response.clarifying_questions)!==JSON.stringify(questions) ||
          slots.length!==refs.length || slots.some((s,i)=>s.source_id!==refs[i].id) || response.task_alignment==null) fail();
      if (points.some(p=>p.citations.length!==1 || p.text!==p.citations[0].quote)) fail();
    } else if (status !== "answered") {
      if (refs.length || slots.length || points.length || kind !== null || origin !== "scope_policy" ||
          called !== false || free || (response.missing_information || []).length) fail();
    } else if (["ai_explanation_draft","ai_partial_draft","ai_evidence_draft","ai_partial_evidence_draft"].includes(kind)) {
      if (!refs.length || requested !== "auto" || response.explanation_status !== (["ai_partial_draft","ai_partial_evidence_draft"].includes(kind) ? "model_checked_partial" : "model_checked_draft") ||
          response.explanation_error != null || slots.length !== refs.length ||
          slots.some((s, index) => s.source_id !== refs[index].id)) fail();
      if (origin === "generated_draft" ? called !== true || !free : origin === "extracted_evidence" ? called !== true || free : called !== false || free) fail();
      const extracted = ["ai_evidence_draft","ai_partial_evidence_draft"].includes(kind);
      if (origin === "extracted_evidence" && !extracted) fail();
      if (extracted) {
        if (free || !["extracted_evidence","verified_replay"].includes(origin) || response.task_alignment == null) fail();
        const labels = ["原文重點","操作步驟","必要輸入","完成條件","適用條件"];
        for (const p of points) {
          const at=p.text.indexOf("："), names=p.text.slice(0,at).split("／"), indices=names.map(x=>labels.indexOf(x));
          if (at<0 || names.length>3 || indices.some((x,i)=>x<0 || (i>0 && x<=indices[i-1])) || p.citations.length!==1 || p.text.slice(at+1)!==p.citations[0].quote) fail();
        }
      }
    } else {
      if (!refs.length || free || (response.missing_information || []).length) fail();
      if (kind === "source_quotes") {
        if (origin !== "source_quotes" || requested === "template") fail();
        // Null remains unknown for the historical selector, not zero model calls.
      } else if (kind === "fixed_template") {
        if (origin !== "fixed_template" || requested !== "template" || called !== false) fail();
      } else fail();
    }
    const context = request.warehouse_context;
    const exported = {
      schema_version:"scm-answer-evidence-v1", record_type:"client_editable_not_server_signed",
      request_id:str(response.request_id, 160), snapshot_id:str(response.snapshot_id,160),
      question:{message:str(request.message, 500), customer_id:str(request.customer_id,80),
        audience:choice(request.audience, ["internal","customer"]),
        requested_presentation:requested,
        declared_warehouse_context:context == null ? null : {
          basic_warehousing:choice(obj(context).basic_warehousing, ["unknown","not_used","used"]),
          wms:choice(context.wms, ["unknown","not_used","used"]), erp_verified:false}},
      result:{status,
        reason:nullable(response.reason), answer:str(response.answer), answer_kind:kind, answer_origin:origin,
        model_called:called, free_generation:free,
        selector_status:nullable(response.selector_status), explanation_status:nullable(response.explanation_status),
        explanation_error:nullable(response.explanation_error), explanation_points:points,
        missing_information:list(response.missing_information || [], 3).map(v => str(v,80))},
      references:refs, evidence_slots:slots, external_actions:[],
      limits:{human_approved:false, semantic_correctness_verified:false, license_applicability:"pending",
        server_signature_verified:false, model_transport_receipt_verified:false,
        source_hash_checked_in_browser:true, literal_quote_binding_checked_in_browser:true,
        independent_evaluation:false,
        warning:"此檔可被修改，不是伺服器簽章、人工核准或產品認證。含問題及來源，請自行保管；不會自動遮蔽正文中的機密。"}
    };
    if (["clarification","ai_limited_draft"].includes(kind)) exported.result.clarifying_questions = response.clarifying_questions.slice();
    if (["ai_partial_draft","ai_partial_evidence_draft"].includes(kind) && response.task_alignment == null) fail();
    if (response.task_alignment != null) {
      const a = obj(response.task_alignment), expected = kind==="ai_limited_draft" ? "limited" : ["ai_explanation_draft","ai_evidence_draft"].includes(kind) ? "complete" : ["ai_partial_draft","ai_partial_evidence_draft"].includes(kind) ? "partial" : "not_established";
      if (a.profile !== (expected==="limited" ? "supported_information_clarification_v1" : "task_units_joint_audit_v1") || a.status !== expected || a.human_approved !== false || a.completeness_certified !== false) fail();
      const inventory = choice(a.inventory,["complete","incomplete","uncertain","not_checked"]);
      if (expected !== "not_established" && inventory !== "complete") fail();
      let previous = 0, answered = 0;
      const requests = list(a.requests,6).map((r,i) => {
        obj(r); const quote = str(r.question_quote,200), at = request.message.indexOf(quote);
        if (r.request_id !== "Q"+(i+1) || Array.from(quote).length < 2 || at < previous || at < 0 || at !== request.message.lastIndexOf(quote)) fail();
        previous = at+quote.length;
        const verdict = choice(r.verdict,["answered","unanswered","evidence_missing","uncertain","not_checked"]);
        const ids = list(r.point_ids,4).map(id => choice(id,points.map(p=>p.point_id)));
        if (new Set(ids).size !== ids.length || (verdict === "answered" ? !ids.length : ids.length)) fail();
        if (expected === "not_established" && verdict !== "not_checked") fail();
        if (expected === "limited" && verdict !== "uncertain") fail();
        if (verdict === "answered") answered++;
        return {request_id:r.request_id,question_quote:quote,verdict,point_ids:ids};
      });
      if (!requests.length || (expected === "complete" && answered !== requests.length) || (expected === "partial" && !(answered > 0 && answered < requests.length))) fail();
      exported.result.task_alignment = {profile:a.profile,status:expected,inventory,requests,human_approved:false,completeness_certified:false};
      if (expected==="limited") {
        const supported=list(a.supported_point_ids,4).map(id=>choice(id,points.map(p=>p.point_id)));
        if (JSON.stringify(supported)!==JSON.stringify(points.map(p=>p.point_id)) ||
            JSON.stringify(a.missing_information)!==JSON.stringify(response.missing_information)) fail();
        exported.result.task_alignment.supported_point_ids=supported;
        exported.result.task_alignment.missing_information=response.missing_information.slice();
      }
    }
    if (response.injection_info != null) {
      const g = obj(response.injection_info), d = obj(g.documents);
      const states = ["allow","block","review","error"];
      const counts = states.map(s => d[s]);
      const p8Profiles = ["lab-horizon-task-v2-shadow","lab-horizon-task-v2-experiment","lab-horizon-task-v2-1024-shadow","lab-horizon-task-v2-1024-experiment","lab-horizon-task-v2-2048-shadow","lab-horizon-task-v2-2048-experiment","lab-horizon-task-v2-2048-rules-input-experiment"];
      const isP8 = p8Profiles.includes(g.profile);
      const guardKeys = ["profile","enabled","input_status","documents","quarantined",
          "local_model_executions","context_rules_enabled","semantic_safety_certified","human_approved"];
      if (g.profile === "contextual-local-v7") guardKeys.push("remote_semantic");
      if (isP8) guardKeys.push("p8");
      if (Object.keys(g).sort().join() !== guardKeys.sort().join() ||
          Object.keys(d).sort().join() !== states.slice().sort().join() ||
          [...counts,g.quarantined,g.local_model_executions].some(n => !Number.isInteger(n) || n < 0 || n > 2001) ||
          counts.reduce((a,b)=>a+b,0) > 2000 || g.quarantined !== d.block+d.review+d.error ||
          g.local_model_executions > counts.reduce((a,b)=>a+b,0)+1 ||
          g.enabled !== true || g.semantic_safety_certified !== false || g.human_approved !== false ||
          g.context_rules_enabled !== (isP8 || ["contextual-local-v1","contextual-local-v2","contextual-local-v3","contextual-local-v4","contextual-local-v5","contextual-local-v6","contextual-local-v7"].includes(g.profile))) fail();
      choice(g.profile,["contextual-local-v1","contextual-local-v2","contextual-local-v3","contextual-local-v4","contextual-local-v5","contextual-local-v6","contextual-local-v7","fusion","rules",...p8Profiles]);
      choice(g.input_status,["not_run",...states]);
      if ((g.input_status !== "allow" && counts.some(n=>n!==0)) ||
          (status === "answered" && (g.input_status !== "allow" || d.allow < 1))) fail();
      exported.result.injection_info = {profile:g.profile,enabled:true,input_status:g.input_status,
        documents:{allow:d.allow,block:d.block,review:d.review,error:d.error},quarantined:g.quarantined,
        local_model_executions:g.local_model_executions,context_rules_enabled:g.context_rules_enabled,
        semantic_safety_certified:false,human_approved:false};
      if (isP8) {
        const p = obj(g.p8), fixed = {"schema_version":1,"input_profile":"contextual-local-v5","document_profile":"lab-horizon-task-v2","manifest_sha256":"6fa25d953dfe91b264a41fcfc57b90f32ab36f060b933ad57110c1e9b687f3b9","threshold":0.8273195700457042,"representation":"text","max_sequence_tokens":512,"task_conditioned":true,"document_context_rules_enabled":false};
        if (g.profile === "lab-horizon-task-v2-2048-rules-input-experiment") fixed.input_profile = "rules";
        if (g.profile.includes("-1024-")) { fixed.document_profile += "-1024"; fixed.max_sequence_tokens = 1024; }
        if (g.profile.includes("-2048-")) { fixed.document_profile += "-2048"; fixed.max_sequence_tokens = 2048; }
        const countKeys = ["shadow_records","document_forward_attempts","document_cache_hits","document_errors","document_reviews","document_not_run","document_dispatch_unknown"];
        if (Object.keys(p).sort().join() !== [...Object.keys(fixed),"mode",...countKeys].sort().join() ||
            Object.entries(fixed).some(([key,value]) => p[key] !== value) ||
            p.mode !== (g.profile.endsWith("-shadow") ? "shadow" : "experiment") ||
            countKeys.some(key => !Number.isInteger(p[key]) || p[key] < 0 || p[key] > 2000) ||
            (p.mode === "experiment" && p.shadow_records !== 0)) fail();
        exported.result.injection_info.p8 = {...p};
      }
      if (g.profile === "contextual-local-v7") {
        const m = obj(g.remote_semantic);
        if (Object.keys(m).sort().join() !== ["provider","model","attempts","submissions","public_attested_only","max_per_query","answer_stages_reserved"].sort().join() ||
            m.provider !== "agy" || m.model !== "gemini-3.8-flash-low" || m.public_attested_only !== true ||
            !Number.isInteger(m.attempts) || !Number.isInteger(m.submissions) || m.submissions < 0 || m.attempts < m.submissions || m.attempts > 2 ||
            m.max_per_query !== 2 || m.answer_stages_reserved !== 4) fail();
        exported.result.injection_info.remote_semantic = {...m};
      }
    } else if (["blocked","inspection_unavailable"].includes(status)) fail();
    if (response.retrieval_info != null) {
      const r = obj(response.retrieval_info);
      exported.result.retrieval_info = {requested:str(r.requested,80), used:str(r.used,80),
        fallback:choice(r.fallback,[true,false]), reason:nullable(r.reason), experimental:choice(r.experimental,[true,false])};
    }
    if (response.selection_info != null) {
      const s = obj(response.selection_info);
      if (!Number.isInteger(s.pool_size) || s.pool_size < 0 || s.pool_size > 40) fail();
      exported.result.selection_info = {
        status:choice(s.status,["selected","insufficient_evidence","fallback"]),
        error:nullable(s.error), model_called:choice(s.model_called,[true,false]), pool_size:s.pool_size};
    }
    if (response.coverage_info != null) {
      const c = obj(response.coverage_info), generated = kind === "ai_explanation_draft";
      if (c.profile !== "question_plan_joint_audit_v1" || c.human_approved !== false || c.completeness_certified !== false) fail();
      const status = choice(c.status, ["model_complete","not_established","not_checked"]);
      const inventory = choice(c.inventory, ["complete","incomplete","uncertain","not_checked"]);
      if ((status === "model_complete") !== generated || (status === "not_checked") !== (inventory === "not_checked") ||
          (generated && inventory !== "complete")) fail();
      let previous = 0;
      const requests = list(c.requests, 6).map((r, index) => {
        obj(r);
        if (r.request_id !== "Q" + (index + 1)) fail();
        const quote = str(r.question_quote, 400), text = request.message, at = text.indexOf(quote);
        if (Array.from(quote).length < 2 || Array.from(quote).length > 200 || at < previous || at < 0 ||
            at !== text.lastIndexOf(quote)) fail();
        previous = at + quote.length;
        const verdict = choice(r.verdict, ["answered","unanswered","evidence_missing","uncertain","not_checked"]);
        const ids = list(r.point_ids, 4).map(id => choice(id, points.map(p => p.point_id)));
        if (new Set(ids).size !== ids.length || (verdict === "not_checked") !== (status === "not_checked") ||
            (generated && (verdict !== "answered" || !ids.length)) || (!generated && ids.length)) fail();
        return {request_id:r.request_id, question_quote:quote, verdict, point_ids:ids};
      });
      if (generated && !requests.length) fail();
      exported.result.coverage_info = {profile:c.profile, status, inventory, requests,
        human_approved:false, completeness_certified:false};
    }
    return exported;
  }
  // A result is not retained after any query/context edit or logout.
  function store() {
    let version = 0, record = null;
    return {clear() { version++; record = null; }, token() { return version; },
      commit(token, value) { if (token !== version) return false; record = value; return true; },
      read() { return record; }};
  }
  return Object.freeze({build, store});
})();
