"""UIA 循环及账号边界回归；不连接真实微信。"""
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wechatauto.uia_driver import WeChatUIA, _find_by
from wechatauto.wx import WeChat, _find_descendant
from wechatauto.param import WxParam
from wechatauto.guia import WeChatGUI
from wechatauto.forward import ForwardOps, parse_send_button
from wechatauto.languages import ui


class Node:
    def __init__(self, identity, *, aid='', cls='', kind='GroupControl', hwnd=22, name=''):
        self.identity = identity
        self.AutomationId = aid
        self.ClassName = cls
        self.ControlTypeName = kind
        self.Name = name
        self.IsOffscreen = False
        self.NativeWindowHandle = hwnd
        self.children = []
        self.reads = 0

    def GetRuntimeId(self):
        return [42, self.identity]

    def GetChildren(self):
        raise AssertionError('GetChildren 无法在兄弟循环内检查超时')

    def GetFirstChildControl(self):
        self.reads += 1
        for index, child in enumerate(self.children):
            child.next_sibling = self.children[index+1] if index+1 < len(self.children) else None
        return self.children[0] if self.children else None

    def GetNextSiblingControl(self):
        return getattr(self, 'next_sibling', None)


class TraversalTests(unittest.TestCase):
    def test_runtime_identity_stops_ancestor_cycle_across_wrappers(self):
        first = Node(1)
        child = Node(2)
        wrapped_first = Node(1)
        first.children = [child]
        child.children = [wrapped_first]
        wrapped_first.children = [child]
        visited = []
        self.assertIsNone(_find_by(first, lambda n: visited.append(n.identity) or False))
        self.assertEqual(visited, [1, 2])
        self.assertEqual(wrapped_first.reads, 0)

    def test_cycle_does_not_hide_valid_sibling(self):
        root = Node(1)
        bad = Node(2)
        match = Node(3)
        root.children = [match, bad]
        bad.children = [root]
        self.assertIs(_find_by(root, lambda n: n is match), match)
        self.assertEqual(root.reads, 1)

    def test_empty_or_unavailable_runtime_id_does_not_merge_distinct_nodes(self):
        for unavailable in (False, True):
            with self.subTest(unavailable=unavailable):
                root, target = Node(1), Node(2)
                root.children = [target]
                if unavailable:
                    root.GetRuntimeId = Mock(side_effect=RuntimeError('元素已失效'))
                    target.GetRuntimeId = Mock(side_effect=RuntimeError('元素已失效'))
                else:
                    root.GetRuntimeId = target.GetRuntimeId = lambda: []
                self.assertIs(_find_by(root, lambda n: n is target), target)

    def test_sibling_cycle_across_wrappers_does_not_trap_enumeration(self):
        root, left, right, wrapped_left = Node(1), Node(2), Node(3), Node(2)
        root.GetFirstChildControl = Mock(return_value=left)
        left.next_sibling, right.next_sibling = right, wrapped_left
        wrapped_left.GetNextSiblingControl = Mock(side_effect=AssertionError('必须在重复节点处停止'))
        visited = []
        self.assertIsNone(_find_by(root, lambda n: visited.append(n.identity) or False))
        self.assertEqual(visited, [1, 3, 2])

    def test_deadline_is_checked_during_sibling_enumeration(self):
        root, first = Node(1), Node(2)
        root.GetFirstChildControl = Mock(return_value=first)
        first.GetNextSiblingControl = Mock(return_value=Node(3))
        with patch('wechatauto.uia_driver.time.monotonic', side_effect=[0, 0, 0, 2, 2]):
            self.assertIsNone(_find_by(root, lambda n: False, deadline=1))
        first.GetNextSiblingControl.assert_called_once()

    def test_moment_lookup_keeps_child_order_and_does_not_repeat_cycle(self):
        root, left, right = Node(1), Node(2), Node(3)
        root.children = [left, right]
        left.children = [root]
        seen = []
        self.assertIs(_find_descendant(root, lambda n: seen.append(n.identity) or n is right), right)
        self.assertEqual(seen, [1, 2, 3])

    def test_depth_limit_does_not_read_children_outside_limit(self):
        root = Node(1)
        root.children = [Node(2)]
        self.assertIsNone(_find_by(root, lambda n: False, max_depth=0))
        self.assertEqual(root.reads, 0)

    def test_expired_search_deadline_performs_no_tree_read(self):
        root = Node(1)
        self.assertIsNone(_find_by(root, lambda n: False, deadline=time.monotonic()-1))
        self.assertEqual(root.reads, 0)


class SearchScopeTests(unittest.TestCase):
    def setUp(self):
        self.main = Node(1, cls='mmui::MainWindow')
        self.engine = object.__new__(WeChatUIA)
        self.engine.hwnd = 22
        self.engine._bound_pid = 202
        self.engine._win = self.main
        self.engine._find_main = Mock(return_value=self.main)
        self.engine._pid_from_hwnd = Mock(side_effect=lambda h: {22:202,23:202,24:202,11:101}.get(h))
        self.engine._search_popup_hwnds = Mock(return_value=[])
        for name in ('GetRootControl', 'ListControl'):
            p = patch('wechatauto.uia_driver.auto.'+name, side_effect=AssertionError('禁止全桌面搜索'))
            p.start()
            self.addCleanup(p.stop)

    def test_new_search_anchor_is_found_inside_bound_window(self):
        result = Node(2, aid='MainView.search_list', kind='ListControl')
        self.main.children = [result]
        self.assertIs(self.engine._find_search_list(.05), result)

    def test_collapsed_group_search_entry_expands_in_both_languages(self):
        for language, name in (('cn', '搜索'), ('en', 'Search')):
            with self.subTest(language=language), patch.object(WxParam, 'LANGUAGE', language):
                master = Node(2, cls='mmui::ChatMasterView')
                stack = Node(3, cls='mmui::XStackedWidget', kind='CustomControl')
                entry = Node(4, cls='mmui::XHBoxView', name=name)
                stack.children = [entry]
                master.children = [stack]
                # 其他聊天面板里即使出现同名控件也不能误点。
                detail = Node(5, cls='mmui::ChatDetailView')
                detail.children = [Node(6, cls='mmui::XHBoxView', name=name)]
                self.main.children = [master, detail]
                edit = Node(7, cls='mmui::XValidatorTextEdit', kind='EditControl', name=name)
                self.engine._search_box_present = Mock(side_effect=[None, edit])
                self.engine._click_ctrl = Mock(return_value=True)
                with patch('wechatauto.uia_driver.time.sleep'):
                    self.assertIs(self.engine._search_box(self.main, expand=True), edit)
                self.engine._click_ctrl.assert_called_once_with(entry)

    def test_filehelper_prefix_search_matches_only_system_conversation(self):
        with patch.object(WxParam, 'LANGUAGE', 'en'):
            self.assertEqual(self.engine._resolve_search_keyword('filehelper')[0], 'File ')
            rows = [Node(2, name='Features'),
                    Node(3, aid='search_item_File', name='File'),
                    Node(4, aid='search_item_File Transfer', name='File Transfer')]
            self.engine._find_search_list = Mock(return_value=SimpleNamespace(GetChildren=lambda: rows))
            results = self.engine._collect_results('File ', target_name='File Transfer')
            self.assertEqual([r['name'] for r in results], ['File Transfer'])
            rows.pop()
            self.assertEqual(self.engine._collect_results('File ', settle=.01,
                                                          target_name='File Transfer'), [])

    def test_missing_result_never_returns_other_account_list(self):
        self.assertIsNone(self.engine._find_search_list(.01))
        self.engine._find_main.assert_called()

    def test_replaced_window_does_not_use_stale_cached_root(self):
        self.main.children = [Node(2, aid='search_list', kind='ListControl')]
        self.engine._find_main.return_value = None
        self.assertIsNone(self.engine._find_search_list(.01))
        self.assertEqual(self.main.reads, 0)

    def test_owned_popup_is_searched_but_foreign_process_is_not(self):
        popup = Node(3, hwnd=23)
        result = Node(4, aid='search_list', kind='ListControl', hwnd=23)
        popup.children = [result]
        self.engine._search_popup_hwnds.return_value = [23,11]
        with patch('wechatauto.uia_driver.auto.ControlFromHandle', return_value=popup) as anchor:
            self.assertIs(self.engine._find_search_list(.05), result)
        anchor.assert_called_once_with(23)

    def test_popup_enumeration_requires_same_process_and_owner_chain(self):
        self.engine._search_popup_hwnds = WeChatUIA._search_popup_hwnds.__get__(self.engine)
        def enum(callback, arg):
            for hwnd in (11,22,23,24):
                callback(hwnd,arg)
        with patch('wechatauto.uia_driver.win32gui.EnumWindows',side_effect=enum), \
             patch('wechatauto.uia_driver.win32gui.IsWindowVisible',return_value=True), \
             patch('wechatauto.uia_driver.win32gui.GetWindow',side_effect=lambda h,flag:{23:22,24:0}.get(h,0)):
            self.assertEqual(self.engine._search_popup_hwnds(22,202),[23])


class MomentBindingTests(unittest.TestCase):
    def test_moment_wrapper_uses_the_clients_bound_window(self):
        client = object.__new__(WeChat)
        client._moment_api = None
        client._gui = SimpleNamespace(main_hwnd=22,_get_uia=Mock(return_value=object()))
        with patch('wechatauto.ui.main.WeChatMainWnd') as factory:
            self.assertIs(client._ensure_moment_api(),factory.return_value)
        factory.assert_called_once_with(hwnd=22)


class ChatOpenTests(unittest.TestCase):
    def test_failed_uia_search_does_not_try_ocr_when_disabled(self):
        gui = object.__new__(WeChatGUI)
        gui._get_uia = Mock(return_value=SimpleNamespace(open_chat=Mock(return_value=False)))
        gui._window_kind = Mock(return_value='main')
        gui.ensure_visible = Mock(side_effect=AssertionError('OCR 关闭时不应操作界面兜底'))
        with patch.object(WxParam, 'ENABLE_OCR', False):
            self.assertFalse(gui.open_chat('wxid_test'))
        gui.ensure_visible.assert_not_called()

    def test_chatwith_does_not_treat_previous_chat_input_as_success(self):
        client = object.__new__(WeChat)
        client._gui = SimpleNamespace(open_chat=Mock(return_value=False),
                                      get_input_box=Mock(return_value=(0, 0, 100, 100)))
        client._db = SimpleNamespace(search_contact=Mock(return_value=[]))
        client._current_chat = previous = object()
        client.who = 'wxid_previous'
        client._wxid = 'wxid_previous'
        self.assertIsNone(client.ChatWith('wxid_test'))
        self.assertIs(client._current_chat, previous)
        self.assertEqual(client._wxid, 'wxid_previous')
        client._gui.get_input_box.assert_not_called()

    def test_real_english_forward_title_and_send_button(self):
        with patch.object(WxParam, 'LANGUAGE', 'en'):
            self.assertEqual(ui('forward_title'), 'WeixinSend To')
            ops = ForwardOps(uia=object(), db=object())
            ops._account_windows = Mock(return_value=(11, [22]))
            with patch('wechatauto.labels.win32gui.GetWindowText', return_value='WeixinSend To'), \
                 patch('wechatauto.labels.win32gui.GetClassName', return_value='Qt51514QWindowIcon'):
                self.assertEqual(ops._top(ui('forward_title')), 22)
            self.assertEqual(parse_send_button('Send'), (True, 1))
            self.assertEqual(parse_send_button('Send To (2)'), (True, 2))

    def test_real_english_member_picker_title(self):
        with patch.object(WxParam, 'LANGUAGE', 'en'):
            ops = ForwardOps(uia=object(), db=object())
            ops._account_windows = Mock(return_value=(11, [22]))
            with patch('wechatauto.labels.win32gui.GetWindowText', return_value='WeixinAdd Members'), \
                 patch('wechatauto.labels.win32gui.GetClassName', return_value='Qt51514QWindowIcon'):
                self.assertEqual(ops._top(ui('picker_title')), 22)
            self.assertEqual(ui('picker_confirm'), 'Finish')

    def test_real_english_moments_relative_time(self):
        from wechatauto.moment import _find_time_tail
        with patch.object(WxParam, 'LANGUAGE', 'en'):
            self.assertEqual(_find_time_tail('12 minute(s) ago').group(), '12 minute(s) ago')

    def test_message_region_uses_virtual_desktop_coordinates(self):
        from PIL import Image
        rect = SimpleNamespace(left=4000, top=500, right=4100, bottom=550,
                               height=lambda: 50)
        with patch('PIL.ImageGrab.grab', return_value=Image.new('RGB', (100, 50), 'white')) as grab:
            WeChatUIA._row_content_point(rect)
        grab.assert_called_once_with(bbox=(4000, 500, 4100, 550), all_screens=True)


if __name__ == '__main__':
    unittest.main()
