"""Two real CAD subprocesses overlap and reopen their independent STEP files."""
import json
from pathlib import Path
import queue
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from build import run_cad_process
from frame_parallel_tasks import DrawingTaskQueue


JOB='''import json,math,os,sys,time
from pathlib import Path
import FreeCAD as App,Part
base=Path(sys.argv[1]);index=int(sys.argv[2]);out=base/str(index);out.mkdir()
(base/(str(index)+'.started')).write_text(str(os.getpid()))
deadline=time.monotonic()+8
while not all((base/(str(i)+'.started')).is_file() for i in (0,1)):
 if time.monotonic()>deadline:raise RuntimeError('CAD workers did not overlap')
 time.sleep(.01)
radius=(2.,5.)[index];height=(9.,11.)[index]
shape=Part.makeCylinder(radius,height)
shape.exportStep(str(out/'frame.step'))
doc=App.newDocument('IndependentFixture')
obj=doc.addObject('Part::Feature','Part');obj.Label='Fixture '+str(index);obj.Shape=shape
doc.recompute();doc.saveAs(str(out/'parametric.FCStd'));App.closeDocument(doc.Name)
actual=Part.read(str(out/'frame.step'))
assert actual.isValid() and len(actual.Solids)==1
assert abs(actual.Volume-math.pi*radius*radius*height)<1e-6
(out/'result.json').write_text(json.dumps({'pid':os.getpid(),'volume':actual.Volume,'valid':actual.isValid()}))
'''


class ParallelCAD(unittest.TestCase):
    def test_two_cad_processes_export_and_readback_without_overwriting(self):
        with tempfile.TemporaryDirectory() as scratch:
            base=Path(scratch);script=base/'job.py';script.write_text(JOB,'utf8')
            scheduler=DrawingTaskQueue(2);results=queue.Queue();threads=[]
            def run(index,event_key):
                try:
                    run_cad_process(sys.executable,[script,base,index],None)
                    results.put((event_key,None))
                except Exception as exc:results.put((event_key,str(exc)))
            for index in (0,1):scheduler.submit(('test',str(index),str(index)),None)
            for index,task in enumerate(scheduler.ready()):
                thread=threading.Thread(target=run,args=(index,task.event_key),daemon=True)
                threads.append(thread);thread.start()
            errors=[]
            for _ in (0,1):
                key,error=results.get(timeout=25)
                if error:errors.append(error)
                scheduler.finish(key)
            for thread in threads:thread.join(1)
            self.assertEqual(errors,[])
            self.assertFalse(scheduler.active)
            rows=[json.loads((base/str(i)/'result.json').read_text()) for i in (0,1)]
            self.assertNotEqual(rows[0]['pid'],rows[1]['pid'])
            self.assertNotEqual(rows[0]['volume'],rows[1]['volume'])
            self.assertNotEqual((base/'0/frame.step').read_bytes(),(base/'1/frame.step').read_bytes())
            self.assertTrue(all((base/str(i)/'parametric.FCStd').is_file() for i in (0,1)))


if __name__=='__main__':unittest.main()
