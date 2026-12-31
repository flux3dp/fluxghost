"""The final device reply confirms or rejects an upload on /ws/control."""

import unittest
from unittest.mock import Mock

from fluxclient.robot.errors import RobotError, RobotSessionError

from fluxghost.api.control_base import control_base_mixin


class UploadCommitTest(unittest.TestCase):
    def setUp(self):
        self.ws = control_base_mixin(object)(uuid='0' * 32)
        for name in ('send_json', 'send_continue', 'send_error', 'send_fatal', 'send_ok'):
            setattr(self.ws, name, Mock())

    def send_two_chunks(self, finish):
        start = Mock(return_value=(Mock(side_effect=[2, 4]), finish))
        self.ws.simple_binary_transfer(start, 'application/fcode', 4, '/SD/jobs/A.fc', self.ws.send_ok)
        self.ws.on_binary_message(b'ab')
        finish.assert_not_called()
        self.ws.on_binary_message(b'cd')
        finish.assert_called_once_with()
        self.assertIsNone(self.ws.binary_handler)

    def test_removed_directory_permits_retry(self):
        self.send_two_chunks(Mock(side_effect=RobotError(error_symbol=('NOT_EXIST', 'NOT_DIR'))))
        self.ws.send_error.assert_called_once_with(('NOT_EXIST', 'NOT_DIR'))
        self.ws.send_ok.assert_not_called()
        self.send_two_chunks(Mock())
        self.ws.send_ok.assert_called_once_with()
        self.ws.send_fatal.assert_not_called()

    def test_lost_session_is_fatal(self):
        self.send_two_chunks(Mock(side_effect=RobotSessionError()))
        self.ws.send_fatal.assert_called_once_with('DISCONNECTED')
        self.ws.send_error.assert_not_called()
        self.ws.send_ok.assert_not_called()
