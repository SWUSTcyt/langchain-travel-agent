"""仅用于本机飞书持久化。密钥和用户配置由 Windows 管理。"""
import sys


class ProtectionError(Exception):
    """不得以明文重试，也不要把系统错误或聊天内容写入日志。"""


def _dpapi(scope, data, *, decrypt):
    if sys.platform != "win32" or not isinstance(data, bytes) or not data:
        raise ProtectionError
    try:
        import pywintypes
        import win32crypt
        from win32cryptcon import CRYPTPROTECT_UI_FORBIDDEN
    except (ImportError, OSError):
        raise ProtectionError from None

    # 附加数据用于隔离不同会话，不是密钥。只禁止界面交互，不启用本机所有用户范围。
    entropy = b"travel/feishu/trips/v2/" + scope
    flags = CRYPTPROTECT_UI_FORBIDDEN
    try:
        if decrypt:
            return win32crypt.CryptUnprotectData(data, entropy, None, None, flags)[1]
        return win32crypt.CryptProtectData(data, None, entropy, None, None, flags)
    except (pywintypes.error, OSError):
        raise ProtectionError from None


def unprotect(scope, ciphertext):
    return _dpapi(scope, ciphertext, decrypt=True)


def protect(scope, plaintext):
    """写入前确认当前用户能读回，尤其不能在迁移时丢失唯一的旧副本。"""
    ciphertext = _dpapi(scope, plaintext, decrypt=False)
    if unprotect(scope, ciphertext) != plaintext:
        raise ProtectionError
    return ciphertext
