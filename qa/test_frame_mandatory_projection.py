"""Every agent-led verification must project the STEP, including legacy chats."""
import sys
from pathlib import Path
from unittest import TestCase,main
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from frame_agent_tools import FrameAgentTools


class MandatoryProjection(TestCase):
    def test_legacy_chat_cannot_skip_projection_on_default_verify(self):
        api=FrameAgentTools.__new__(FrameAgentTools)
        api._previous=lambda:{'model_decision':{}}
        api._decode=lambda:'synthetic.dxf'
        api.output=Path('synthetic-model');api.sha='synthetic-source'
        api.python=sys.executable;api.stop=None;api.feature_items={}
        api.require_detail_review=False;api._units=lambda:{'status':'resolved'}
        with patch('frame_detail_audit.audit_drawing_step',side_effect=RuntimeError('audit invoked')) as audit:
            with self.assertRaisesRegex(RuntimeError,'audit invoked'):
                api._audit_details('current',Path('unused'))
        self.assertIs(audit.call_args.kwargs['project_outline'],True)


if __name__=='__main__':
    main()
