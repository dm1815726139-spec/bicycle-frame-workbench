"""Per-chat jobs, bounded FIFO scheduling, and generation-safe event routing.

The desktop owns this registry on its UI thread. Workers only put events on
the desktop queue; they never read the selected drawing or modify the registry.
"""
from collections import deque
from dataclasses import dataclass,field
import threading
import uuid


@dataclass
class DrawingTask:
    key:tuple
    target:object
    label:str
    kind:str='model'
    stop:object=field(default_factory=threading.Event)
    generation:str=field(default_factory=lambda:uuid.uuid4().hex)
    state:str='queued'
    status:str='正在排队，等待空闲位置…'

    @property
    def request(self):
        return (*self.key,self.stop)

    @property
    def event_key(self):
        return (*self.key,self.generation)


class DrawingTaskQueue:
    def __init__(self,limit=2):
        self.limit=max(1,min(4,int(limit)))
        self.active={}
        self.history=deque(maxlen=20)

    def submit(self,key,target,*,label='',kind='model',stop=None):
        key=tuple(key)
        if key in self.active:
            raise ValueError('当前会话已有运行或排队任务。')
        task=DrawingTask(key,target,label,kind,stop or threading.Event())
        self.active[key]=task
        return task

    def ready(self):
        slots=self.limit-sum(t.state in ('running','stopping') for t in self.active.values())
        picked=[]
        for task in self.active.values():
            if len(picked)>=slots:
                break
            if task.state=='queued':
                task.state='running'
                task.status='正在生成投影核查…' if task.kind=='projection' else '正在连接助手并读取图纸…'
                picked.append(task)
        return picked

    def event_task(self,event_key):
        if len(event_key)!=4:
            return None
        task=self.active.get(tuple(event_key[:3]))
        return task if task is not None and task.generation==event_key[3] else None

    def finish(self,event_key,state='finished',status='已完成'):
        task=self.event_task(event_key)
        if task is None:
            return None
        del self.active[task.key]
        task.state=state;task.status=status
        task.target=None  # Release captured settings, credentials and source context.
        self.history.appendleft(task)
        return task

    def cancel(self,key):
        task=self.active.get(tuple(key))
        if task is None:
            return None
        task.stop.set()
        if task.state=='queued':
            self.finish(task.event_key,'cancelled','已取消排队')
        else:
            task.state='stopping';task.status='正在停止本任务…'
        return task

    def cancel_all(self):
        for key in list(self.active):
            self.cancel(key)

    def counts(self):
        return {'running':sum(t.state in ('running','stopping') for t in self.active.values()),
                'queued':sum(t.state=='queued' for t in self.active.values())}
