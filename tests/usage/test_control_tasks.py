"""Sub-tasks of /ws/control (`task <name>` and the commands sent while one is open).

No server and no device: the handler methods are called on a bare instance with a stand-in robot.
What is pinned here is what other machines keep now that HEXA II's control_task shares the code:
which robot method a task name opens, and how a command reaches the device inside each task.
"""

import unittest
from unittest import mock

from fluxghost.api.control import BINARY_MODE_TASKS, control_api_mixin

ControlApi = control_api_mixin(object)


class Task:
    def __init__(self, name):
        self.task_name = name
        self.binary_cmd = mock.Mock(return_value='ok binary')
        self.jsonrpc_req = mock.Mock(return_value='{"id": 1}')
        self.quit = mock.Mock()


class Robot:
    """A fluxclient robot with every sub-task; each opens a task named after itself."""

    def __init__(self, tasks=('auto_cover', 'cartridge_io', 'control_task', 'red_laser_measure', 'z_speed_limit_test')):
        self._backend = mock.Mock()
        self._backend.make_cmd.return_value = 'ok framed'
        for name in tasks:
            setattr(self, name, mock.Mock(return_value=Task(name)))


def make_api(robot):
    api = ControlApi.__new__(ControlApi)
    api.robot = robot
    api.send_ok = mock.Mock()
    api.send_error = mock.Mock()
    return api


class TaskCommandTest(unittest.TestCase):
    def test_each_task_name_opens_the_robot_method_of_that_name(self):
        for name in ('auto_cover', 'cartridge_io', 'control_task', 'red_laser_measure', 'z_speed_limit_test'):
            with self.subTest(task=name):
                robot = Robot()
                api = make_api(robot)
                api.handle_task_command(name)
                getattr(robot, name).assert_called_once_with()
                self.assertEqual(api.task.task_name, name)
                api.send_ok.assert_called_once_with(task=name)
                api.send_error.assert_not_called()

    def test_a_fluxclient_without_control_task_still_opens_the_other_tasks(self):
        # fluxclient 2.10.6 and older: no control_task on the robot
        old = ('auto_cover', 'cartridge_io', 'red_laser_measure', 'z_speed_limit_test')
        for name in old:
            with self.subTest(task=name):
                robot = Robot(tasks=old)
                api = make_api(robot)
                api.handle_task_command(name)
                getattr(robot, name).assert_called_once_with()
                api.send_ok.assert_called_once_with(task=name)

    def test_a_fluxclient_without_control_task_says_unknown_task_for_it(self):
        # Beam Studio reads "Unknown task" as "this backend is too old for HEXA II"
        api = make_api(Robot(tasks=('auto_cover', 'cartridge_io', 'red_laser_measure', 'z_speed_limit_test')))
        api.handle_task_command('control_task')
        api.send_error.assert_called_once_with('Unknown task: control_task')
        api.send_ok.assert_not_called()

    def test_a_name_that_is_not_a_task_is_unknown_even_when_the_robot_has_such_a_method(self):
        robot = Robot()
        robot.kick = mock.Mock()
        api = make_api(robot)
        api.handle_task_command('kick')
        api.send_error.assert_called_once_with('Unknown task: kick')
        robot.kick.assert_not_called()


class SubTaskMessageTest(unittest.TestCase):
    def open_task(self, name):
        robot = Robot()
        api = make_api(robot)
        api.handle_task_command(name)
        api.send_ok.reset_mock()
        return api, robot, api.task

    def test_only_the_binary_mode_tasks_send_a_command_unframed(self):
        self.assertEqual(BINARY_MODE_TASKS, {'cartridge_io', 'control_task'})
        for name in ('cartridge_io', 'control_task'):
            with self.subTest(task=name):
                api, robot, task = self.open_task(name)
                api.on_sub_task_message('M17')
                task.binary_cmd.assert_called_once_with(b'M17')
                robot._backend.make_cmd.assert_not_called()
                api.send_ok.assert_called_once_with(data='ok binary')

    def test_the_other_tasks_keep_the_framed_command(self):
        for name in ('auto_cover', 'red_laser_measure', 'z_speed_limit_test'):
            with self.subTest(task=name):
                api, robot, task = self.open_task(name)
                api.on_sub_task_message('start')
                robot._backend.make_cmd.assert_called_once_with(b'start')
                task.binary_cmd.assert_not_called()
                api.send_ok.assert_called_once_with(data='ok framed')

    def test_what_beam_studio_sends_inside_cartridge_io_never_reaches_the_command_path(self):
        # the ink cartridge panel sends jsonrpc_req and quit only (Beam Studio control.ts)
        api, robot, task = self.open_task('cartridge_io')
        api.on_sub_task_message('jsonrpc_req \'{"id": 1, "method": "status"}\'')
        task.jsonrpc_req.assert_called_once_with('{"id": 1, "method": "status"}')
        api.on_sub_task_message('quit')
        task.quit.assert_called_once_with()
        task.binary_cmd.assert_not_called()
        robot._backend.make_cmd.assert_not_called()


if __name__ == '__main__':
    unittest.main()
