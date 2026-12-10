"""Exercise the workbench's bounded follow-up on a promise or a missing source detail."""
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import frame_assistant


class DetailWorkflow(unittest.TestCase):
    def test_large_verification_is_parseable_without_workflow_and_full_measurements_are_recoverable(self):
        import hashlib
        import json
        import tempfile
        from frame_agent_tools import measurement_page
        from frame_mcp import MODEL_RECEIPT_BYTES,_model_text
        source,plan="a"*64,"b"*64
        step_bytes=b"self-made test fixture"
        sha=hashlib.sha256(step_bytes).hexdigest()
        long_note='孔位与板厚，逐项重测。"\n'*1600
        checks=[dict(field="length",passed=True,measured=36,expected=36,unit="mm") for _ in range(500)]
        checks[-1]=dict(field="pilot bore",passed=False,measured=4.2,expected=4.5,unit="mm")
        audit=dict(source_sha256=source,plan_sha256=plan,step_sha256=sha,report_sha256="d"*64,counts={"missing":1},
                   checks=[dict(id="hole",label="现场孔径",status="missing",reason=long_note,
                                measured={"witnesses":[long_note]})])
        measured=dict(valid=False,connected=False,solid_count=11,step_sha256=sha,parameter_checks=checks)
        result=dict(ok=True,source_sha256=source,plan_sha256=plan,verified=measured,detail_audit=audit)
        for extra in ({},{"workflow":{"stage":"verified","status":"partial","long_field":long_note}}):
            body=_model_text("verify_frame",{**result,**extra})
            self.assertLessEqual(len(body.encode("utf-8")),MODEL_RECEIPT_BYTES)
            compact=json.loads(body)
            self.assertEqual((compact["source_sha256"],compact["plan_sha256"],compact["verified"]["step_sha256"]),(source,plan,sha))
            self.assertEqual(compact["verified"]["failed_parameter_checks"],1)
            self.assertEqual(compact["verified"]["parameter_checks"][0]["field"],"pilot bore")
            self.assertEqual(compact["detail_audit"]["report_sha256"],audit["report_sha256"])
        self.assertLessEqual(len(_model_text("audit_frame_details",{"ok":True,"detail_audit":audit}).encode("utf8")),
                             MODEL_RECEIPT_BYTES)
        with tempfile.TemporaryDirectory() as temp:
            directory=Path(temp)
            (directory/"frame.step").write_bytes(step_bytes)
            (directory/"validation.json").write_text(json.dumps({"drawing_plan":{"model_decision":{
                "source_sha256":source,"plan_sha256":plan}},"independent_step_check":measured}),"utf8")
            (directory/"detail_audit.json").write_text(json.dumps(audit),"utf8")
            page=measurement_page(directory,source,plan,dict(offset=499,limit=1))["evidence"]
            self.assertEqual((page["total"],page["items"][0]["field"],page["next_offset"]),(500,"pilot bore",None))
            at=0;fragments=[]
            while at is not None:
                args=dict(section="checks",item_index=0,char_offset=at)
                response=measurement_page(directory,source,plan,args)
                self.assertLessEqual(len(json.dumps(response,ensure_ascii=False).encode()),MODEL_RECEIPT_BYTES)
                row=response["evidence"]
                fragments.append(row["json_fragment"])
                at=row["next_char_offset"]
            self.assertEqual(json.loads("".join(fragments)),audit["checks"][0])
            (directory/"frame.step").write_bytes(b"another STEP")
            with self.assertRaisesRegex(ValueError,"不一致"):measurement_page(directory,source,plan,{})

    def test_desktop_followup_keeps_modeling_goal_after_reopening_only_button_chat(self):
        import json
        import tempfile
        from types import SimpleNamespace
        from unittest.mock import Mock
        import frame_app
        from frame_app import Workbench
        with tempfile.TemporaryDirectory() as name:
            folder=Path(name)
            source=folder/"student.dxf"
            source.write_text("classroom fixture","ascii")
            app=Mock(active="sheet",pid="project",request=None,config={},engine="deepseek",session_keys={})
            app.pending_images.return_value=[]
            app.models={}
            app.state={"name":"Classroom","chats":{"sheet":[]}}
            app.unknown={"sheet":{"path":str(source)}}
            app.recoverable_plan.return_value=None
            app.connection_status.return_value={"ready":True}
            app.chat_output.return_value=folder/"model"
            app.convos.curselection.return_value=(0,)
            app.input.get.return_value="请查看这次结果。"
            app.new_chat.side_effect=AssertionError("Follow-up must stay in the selected chat")
            app.selected_chat.return_value={"id":"test","messages":[]}
            def inline_thread(target,daemon):
                return SimpleNamespace(start=target)
            with patch.object(frame_app.threading,"Thread",side_effect=inline_thread), \
                 patch.object(frame_app,"harness_turn",return_value="课堂回执") as runtime:
                Workbench.send(app,standard=True)
                chat=json.loads(json.dumps(app.selected_chat.return_value))
                self.assertEqual(chat["detail_workflow"],"build_and_audit")
                self.assertEqual(runtime.call_args.kwargs["context"]["detail_workflow"],"build_and_audit")
                chat["frame_harness_session"]="bound-session"
                for legacy_prompt in (None,frame_app.NEW_DRAWING_PROMPT,frame_app._PREVIOUS_NEW_DRAWING_PROMPT,"只想查看管材表。"):
                    saved=json.loads(json.dumps(chat))
                    if legacy_prompt is not None:
                        saved.pop("detail_workflow")
                        saved["messages"][0]["content"]=legacy_prompt
                    app.selected_chat.return_value=saved
                    app.request=None
                    from frame_parallel_tasks import DrawingTaskQueue
                    app._task_manager=DrawingTaskQueue()
                    Workbench.send(app)
                    self.assertEqual(runtime.call_args.args[2],"bound-session")
                    self.assertEqual(runtime.call_args.kwargs["context"].get("detail_workflow"),
                                     None if legacy_prompt=="只想查看管材表。" else "build_and_audit")
                self.assertIsNone(frame_app.drawing_workflow_for_chat({**chat,"drawing_agent":"local"}))

    def run_turn(self, first, goal=True):
        calls=[]
        def attempt(prompt, directory, binding, provider, observe, stop, context, malformed):
            calls.append(prompt)
            observe('bind','session-id')
            if len(calls)==1:
                for event,payload in first[1]:
                    observe(event,payload)
                return first[0]
            return '完成核查'
        context={'source':'input.dwg','model_id':None}
        if goal: context['detail_workflow']='build_and_audit'
        with patch.object(frame_assistant,'load_provider'), patch.object(frame_assistant,'_harness_attempt',side_effect=attempt):
            frame_assistant.harness_turn('建模',Path.cwd(),None,{},'',lambda *_:None,threading.Event(),context=context)
        return calls

    def test_unfulfilled_promise_and_real_blocker(self):
        self.assertEqual(len(self.run_turn(('我会先查看原图。',[]))),2)
        self.assertEqual(len(self.run_turn(('请确认这张图的单位。',[]))),1)
        self.assertEqual(len(self.run_turn(('我会先查看原图。',[]),False)),1)

    def test_missing_in_source_check(self):
        missing={'detail_audit':{'checks':[{'label':'连接板','status':'missing'}]}}
        self.assertEqual(len(self.run_turn(('完成',[('built',{}),('verified',missing)]))),2)
        matched={'detail_audit':{'checks':[{'label':'连接板','status':'matched'}]}}
        self.assertEqual(len(self.run_turn(('完成',[('built',{}),('verified',matched)]))),1)

    def test_prebuild_ledger_resumes_without_user_confirmation(self):
        items = {"pending_ids":["drawing-A"], "status":"awaiting_review"}
        calls = self.run_turn(("请确认是否继续。",[("workflow",items)]))
        self.assertEqual(len(calls),2)
        self.assertIn("drawing-A",calls[1])
        self.assertIn("build_scope=partial",calls[1])

    def test_signed_mismatch_requests_one_specific_review(self):
        audit={'detail_audit':{'checks':[{'id':'guide-side','status':'mismatch'},
                                         {'id':'thread-depth','status':'unresolved'}]}}
        prompts=self.run_turn(('已完成核验',[('verified',audit)]))
        self.assertEqual(len(prompts),2)
        self.assertIn('guide-side',prompts[1])
        self.assertNotIn('thread-depth',prompts[1])

    def test_new_plan_cannot_inherit_previous_step_receipt(self):
        receipts = {}
        for kind,plan in (("built","first"),("verified","first"),("workflow","second")):
            frame_assistant.remember_receipt(receipts,kind,{"plan_sha256":plan})
        self.assertEqual(set(receipts),{"workflow"})
        self.assertIn("尚无 STEP",frame_assistant._detail_followup("完成",receipts))

    def test_projection_locates_real_error_and_keeps_other_detail_review(self):
        audit={"projection_review":{"physical_markers":[{"id":"pilot","label":"内孔","status":"missing",
               "handles":["FA"],"location_xz_mm":[15,32]}],"findings":[{"id":"side-source-1",
               "direction":"source_only","location_xz_mm":[9,8],"source_refs":[{"handle":"CF"}]}]},
               "method_review":{"items":[{"topic":"radial_hole","status":"needs_review"}]}}
        calls=self.run_turn(("完成回读",[("verified",{"detail_audit":audit})]))
        self.assertEqual(len(calls),2)
        for required in ("X 15","FA","CF","radial_hole","family=projection"):
            self.assertIn(required,calls[1])


if __name__=='__main__':
    unittest.main()
