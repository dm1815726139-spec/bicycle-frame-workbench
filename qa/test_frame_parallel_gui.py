"""Exercise the actual hidden Tk workbench; provider calls are local fixtures."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import tkinter as tk
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frame_app import Workbench
from qa.agent_plan_roundtrip import create_drawing


class ParallelGUI(unittest.TestCase):
    def test_real_ui_switching_drafts_task_list_and_two_background_jobs(self):
        with tempfile.TemporaryDirectory() as scratch:
            base=Path(scratch);home=base/'workbench_state';home.mkdir()
            imported={}
            for name in ('a','b'):
                path=base/(name+'.dxf');create_drawing(path)
                imported[name]={'mode':'new_drawing','path':str(path),
                                'source_sha256':hashlib.sha256(path.read_bytes()).hexdigest()}
            store={'connection':{'engine':'deepseek'},'current':'default','projects':{'default':
                   {'name':'Independent concurrency test','models':[],'chats':{},'imported':imported}}}
            (home/'workspace.json').write_text(json.dumps(store),'utf8')
            entered={name:threading.Event() for name in ('a','b')};release=threading.Event()
            def runtime(prompt,directory,binding,settings,key,post,stop,*,context):
                name=Path(context['source']).stem
                post('bind','test-'+name);entered[name].set()
                while not release.wait(.01):
                    if stop.is_set():raise RuntimeError('test cancelled')
                return 'offline fixture '+name
            window=tk.Tk();window.withdraw()
            app=None
            try:
                with patch('frame_app.connection_status',return_value={'ready':True,'label':'Fixture','detail':'offline'}), \
                     patch('frame_app.harness_turn',side_effect=runtime):
                    app=Workbench(window,root=base)
                    def select(name):
                        app.tree.selection_set('drawing_'+name);app.on_model();window.update()
                    select('a');app.input.insert('1.0','draft A')
                    select('b');self.assertEqual(app.input.get('1.0','end-1c'),'')
                    app.input.insert('1.0','draft B')
                    select('a');self.assertEqual(app.input.get('1.0','end-1c'),'draft A')
                    app.send();select('b')
                    self.assertEqual(app.input.get('1.0','end-1c'),'draft B')
                    app.send();app.show_tasks();window.update()
                    self.assertTrue(entered['a'].wait(2));self.assertTrue(entered['b'].wait(2))
                    self.assertEqual(app._task_manager.counts()['running'],2)
                    self.assertEqual(len(app.task_tree.get_children()),2)
                    select('a');self.assertIsNotNone(app.request)
                    self.assertFalse(any(t.stop.is_set() for t in app._task_manager.active.values()))
                    release.set()
                    end=time.monotonic()+5
                    while app._task_manager.active and time.monotonic()<end:
                        window.update();time.sleep(.01)
                    self.assertFalse(app._task_manager.active)
                    for name in ('a','b'):
                        chat=app.state['chats']['drawing_'+name][0]
                        self.assertEqual(chat['frame_harness_session'],'test-'+name)
                        self.assertEqual(chat['messages'][-1]['content'],'offline fixture '+name)
                    self.assertEqual(app.active,'drawing_a')
                    self.assertEqual(len(app.task_tree.get_children()),2)
            finally:
                release.set()
                if app:app.close()
                else:window.destroy()


if __name__=='__main__':unittest.main()
