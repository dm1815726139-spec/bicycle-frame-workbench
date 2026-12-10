import hashlib
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frame_parallel_tasks import DrawingTaskQueue
from frame_app import Workbench


class Scheduler(unittest.TestCase):
    def test_limit_fifo_and_queued_cancellation(self):
        tasks=DrawingTaskQueue(2)
        a,b,c,d=[tasks.submit(('p',name,name),lambda:None) for name in 'abcd']
        self.assertEqual(tasks.ready(),[a,b])
        tasks.cancel(c.key)
        self.assertIsNone(c.target)
        self.assertEqual(tasks.counts(),{'running':2,'queued':1})
        tasks.finish(a.event_key)
        self.assertEqual(tasks.ready(),[d])

    def test_running_stop_holds_slot_until_exit_and_never_stops_other(self):
        tasks=DrawingTaskQueue(1)
        a=tasks.submit(('p','a','a'),lambda:None)
        b=tasks.submit(('p','b','b'),lambda:None)
        tasks.ready();tasks.cancel(a.key)
        self.assertTrue(a.stop.is_set());self.assertFalse(b.stop.is_set())
        self.assertEqual(tasks.ready(),[])
        tasks.finish(a.event_key,'cancelled')
        self.assertEqual(tasks.ready(),[b])

    def test_duplicate_and_stale_generation(self):
        tasks=DrawingTaskQueue()
        a=tasks.submit(('p','a','chat'),lambda:None)
        with self.assertRaises(ValueError):tasks.submit(a.key,lambda:None)
        tasks.finish(a.event_key)
        b=tasks.submit(a.key,lambda:None)
        self.assertIsNone(tasks.event_task(a.event_key))
        self.assertIsNone(tasks.finish(a.event_key))
        self.assertIs(tasks.event_task(b.event_key),b)

    def test_cancel_all_and_limit_change(self):
        tasks=DrawingTaskQueue(1)
        a,b,c=[tasks.submit(('p',name,name),lambda:None) for name in 'abc']
        tasks.ready();tasks.limit=2
        self.assertEqual(tasks.ready(),[b])
        tasks.cancel_all()
        self.assertTrue(all(t.stop.is_set() for t in (a,b,c)))
        self.assertEqual(tasks.counts(),{'running':2,'queued':0})


class ParallelDesktop(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.base=Path(folder.name)
        app=self.app=Workbench.__new__(Workbench)
        app._task_manager=DrawingTaskQueue(2)
        app.pid='project';app.active='drawing_a'
        app.config={'engine':'deepseek'};app.session_keys={'deepseek':'test-key','kimi':'test-other-key'}
        app.models={};app.assets={};app.unknown={};app.events=queue.Queue();app.image_drafts={}
        self.chats={name:{'id':name+'-chat','title':name,'messages':[]} for name in ('drawing_a','drawing_b','drawing_c')}
        app.state={'name':'parallel fixture','chats':{name:[chat] for name,chat in self.chats.items()}}
        app.projects={'project':app.state}
        app.convos=Mock();app.convos.curselection.return_value=(0,)
        app.input=Mock();app.input.get.return_value='Build the selected drawing.'
        app.chat_info=Mock()
        app.selected_chat=lambda:self.chats[app.active]
        app.pending_images=lambda:[];app.recoverable_plan=lambda chat:None
        app.finish_edit=lambda save:True;app.connection_status=lambda:{'ready':True}
        app.result_ready=lambda path:True
        app.chat_output=lambda pid,token:self.base/token/'model'
        app.refresh_chats=Mock();app.persist=Mock();app.refresh_task_view=Mock();app.on_chat=Mock();app.log=Mock()
        app.check_new_receipt=lambda result,folder,sha,local:result['identity']
        for name in self.chats:
            path=self.base/(name+'.dxf');path.write_text('synthetic fixture '+name,'utf8')
            app.unknown[name]={'path':str(path),'source_sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
        self.entered={name:threading.Event() for name in self.chats}
        self.release={name:threading.Event() for name in self.chats}
        self.captured={};self.capture_lock=threading.Lock()
        self.runtime=patch('frame_app.harness_turn',side_effect=self.harness)
        self.runtime.start();self.addCleanup(self.runtime.stop)

    def tearDown(self):
        self.app._task_manager.cancel_all()
        for event in self.release.values():event.set()
        self.drain_until(lambda:not self.app._task_manager.active)

    def harness(self,prompt,directory,binding,settings,key,post,stop,*,context):
        name=Path(context['source']).stem
        with self.capture_lock:self.captured[name]=(dict(context),dict(settings),key)
        self.entered[name].set()
        post('bind','session-'+name);post('progress','Reading '+name)
        while not self.release[name].wait(.01):
            if stop.is_set():raise RuntimeError('stopped fixture')
        if stop.is_set():raise RuntimeError('stopped fixture')
        out=Path(context['output_dir']);out.mkdir(parents=True,exist_ok=True)
        (out/'frame.step').write_bytes(('synthetic serialization '+name).encode())
        sha=hashlib.sha256(Path(context['source']).read_bytes()).hexdigest()
        identity={'source_sha256':sha,'plan_sha256':hashlib.sha256(name.encode()).hexdigest(),
                  'step_sha256':hashlib.sha256((out/'frame.step').read_bytes()).hexdigest()}
        result={'ok':True,'identity':identity,'verified':{'valid':True,'solid_count':1}}
        post('built',result);post('verified',result)
        return 'Finished '+name

    def pump(self):
        while True:
            try:item=self.app.events.get_nowait()
            except queue.Empty:return
            self.app.handle(*item)

    def drain_until(self,predicate,timeout=5):
        end=time.monotonic()+timeout
        while time.monotonic()<end:
            self.pump()
            if predicate():return True
            time.sleep(.01)
        self.pump()
        return predicate()

    def submit(self,name):
        self.app.active=name
        self.app.send()

    def test_two_workers_overlap_third_queues_and_results_follow_original_chat(self):
        self.submit('drawing_a');self.submit('drawing_b');self.submit('drawing_c')
        self.assertTrue(self.entered['drawing_a'].wait(2))
        self.assertTrue(self.entered['drawing_b'].wait(2))
        self.assertFalse(self.entered['drawing_c'].is_set())
        self.assertEqual(self.app._task_manager.counts(),{'running':2,'queued':1})
        self.app.config['engine']='kimi'  # Running and queued jobs keep submission-time provider settings.
        self.release['drawing_b'].set()
        self.assertTrue(self.drain_until(lambda:self.entered['drawing_c'].is_set()))
        self.assertFalse(self.release['drawing_a'].is_set())
        self.release['drawing_a'].set();self.release['drawing_c'].set()
        self.assertTrue(self.drain_until(lambda:not self.app._task_manager.active))
        self.assertEqual(self.app.active,'drawing_c')
        for name,chat in self.chats.items():
            self.assertEqual(chat['frame_harness_session'],'session-'+name)
            self.assertEqual(chat['messages'][-1],{'role':'assistant','content':'Finished '+name})
            self.assertTrue(chat['has_model'])
            context,settings,key=self.captured[name]
            self.assertEqual(settings['engine'],'deepseek');self.assertEqual(key,'test-key')
            self.assertEqual(context['source'],self.app.unknown[name]['path'])
            self.assertIn(chat['id'],context['output_dir'])
        self.assertEqual(len({row[0]['output_dir'] for row in self.captured.values()}),3)

    def test_stop_current_does_not_cancel_other_and_queued_cancel_never_calls_provider(self):
        self.submit('drawing_a');self.submit('drawing_b');self.submit('drawing_c')
        self.app.stop()  # Cancel only queued C.
        self.assertFalse(self.entered['drawing_c'].is_set())
        self.app.active='drawing_b';self.app.stop()
        self.assertTrue(self.drain_until(lambda:('project','drawing_b','drawing_b-chat') not in self.app._task_manager.active))
        a=self.app._task_manager.active[('project','drawing_a','drawing_a-chat')]
        self.assertFalse(a.stop.is_set())
        self.release['drawing_a'].set()
        self.assertTrue(self.drain_until(lambda:not self.app._task_manager.active))
        self.assertTrue(self.chats['drawing_a']['has_model'])
        self.assertIn('已停止',self.chats['drawing_b']['messages'][-1]['content'])
        self.assertIn('未启动',self.chats['drawing_c']['messages'][-1]['content'])
        self.assertNotIn('drawing_c',self.captured)

    def test_late_events_do_not_update_replacement_run(self):
        key=('project','drawing_a','drawing_a-chat')
        old=self.app._task_manager.submit(key,lambda:None)
        self.app._task_manager.finish(old.event_key)
        current=self.app._task_manager.submit(key,lambda:None)
        self.app.handle('bind',old.event_key,'wrong-old-session')
        self.app.handle('reply',old.event_key,('assistant','wrong old result'))
        self.assertNotIn('frame_harness_session',self.chats['drawing_a'])
        self.assertIs(self.app._task_manager.active[key],current)
        self.app._task_manager.cancel(key)


if __name__=='__main__':unittest.main()
