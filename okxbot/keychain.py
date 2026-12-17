"""Store exchange secrets in the macOS user Keychain."""

import ctypes as ct
import json
import sys

from .strategy import UserError


class Keychain:
    def __init__(self, instance):
        self.service = f"com.okx-spot-workbench.{instance}".encode()
        self.framework = None

    def api(self):
        if self.framework is not None:
            return self.framework
        if sys.platform != "darwin":
            raise UserError("凭证需要 macOS 钥匙串。当前系统可以运行策略和回测。")
        security = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        pointer = ct.c_void_p
        uint = ct.c_uint32
        text = ct.c_char_p
        security.SecKeychainFindGenericPassword.argtypes = [
            pointer, uint, text, uint, text, ct.POINTER(uint), ct.POINTER(pointer), ct.POINTER(pointer),
        ]
        security.SecKeychainAddGenericPassword.argtypes = [
            pointer, uint, text, uint, text, uint, pointer, ct.POINTER(pointer),
        ]
        security.SecKeychainItemModifyAttributesAndData.argtypes = [pointer, pointer, uint, pointer]
        security.SecKeychainItemFreeContent.argtypes = [pointer, pointer]
        for name in ("SecKeychainFindGenericPassword", "SecKeychainAddGenericPassword",
                     "SecKeychainItemModifyAttributesAndData", "SecKeychainItemFreeContent"):
            getattr(security, name).restype = ct.c_int32
        cf.CFRelease.argtypes = [pointer]
        cf.CFRelease.restype = None
        self.framework = (security, cf)
        return self.framework

    @staticmethod
    def check(status):
        if status:
            raise UserError(f"无法访问 macOS 钥匙串（{status}）。请解锁登录钥匙串并允许本应用访问。")

    def load(self, mode):
        security, _ = self.api()
        account = mode.encode()
        length, data = ct.c_uint32(), ct.c_void_p()
        status = security.SecKeychainFindGenericPassword(
            None, len(self.service), self.service, len(account), account, ct.byref(length), ct.byref(data), None,
        )
        if status == -25300:
            return None
        self.check(status)
        try:
            return json.loads(ct.string_at(data, length.value))
        except (ValueError, UnicodeError) as exc:
            raise UserError("钥匙串中的凭证格式异常，请重新填写并测试连接。") from exc
        finally:
            security.SecKeychainItemFreeContent(None, data)

    def save(self, mode, credentials):
        security, cf = self.api()
        account = mode.encode()
        payload = json.dumps(credentials, ensure_ascii=True).encode()
        data = ct.create_string_buffer(payload)
        item = ct.c_void_p()
        status = security.SecKeychainFindGenericPassword(
            None, len(self.service), self.service, len(account), account, None, None, ct.byref(item),
        )
        if status == -25300:
            self.check(security.SecKeychainAddGenericPassword(
                None, len(self.service), self.service, len(account), account, len(payload), data, None,
            ))
            return
        self.check(status)
        try:
            self.check(security.SecKeychainItemModifyAttributesAndData(item, None, len(payload), data))
        finally:
            cf.CFRelease(item)
