from boot import *
from boot import _optional_module, _StubCrafting, _StubStore, _HERE_DIR
import config
from config import *


from session import Session
from srv_1 import SrvPart1
from srv_2 import SrvPart2
from srv_3 import SrvPart3


class Server(SrvPart1, SrvPart2, SrvPart3):
    pass
