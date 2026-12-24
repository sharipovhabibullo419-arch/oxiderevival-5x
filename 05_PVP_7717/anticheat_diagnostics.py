"""Offline diagnostic probes using current geometry and movement semantics."""
from types import SimpleNamespace as NS
from sess_2 import SessPart2
from config import HEAD_HITBOXES


def _probe_move(pos, dt):
    flags=[]
    class Probe:
        position=(0.,0.,0.)
        _ac_prev=((0.,0.,0.),100.)
        _ac_grace=0.
        _ac_win=[0.,0.]
        _ac_rise=0.
        _ac_wall_reject=False
        _ac_safe_position=(0.,0.,0.)
        in_vehicle=fly_mode=noclip_mode=dead=False
        net_id=1
        server=NS(world=NS(terrain=None))
        def ac_exempt(self):return False
        def ac_wall_cross(self,*args):return False
        def ac_motion_guard(self,*args):return False
        def ac_flag(self,kind,detail=''):
            flags.append(kind);self._ac_wall_reject=True;self._ac_rollback_position=self.position
        def _ac_angle_diff(self,a,b):return abs(a-b)
    p=Probe()
    SessPart2.ac_move(p,{'position':pos,'state':0,'yRotation':0.},100.+dt)
    return flags,p


def run_diagnostics(kind='all'):
    kinds=('wall','speed','jump','head') if kind=='all' else (kind,)
    results={}
    for name in kinds:
        if name=='wall':
            w=NS(net_id=3,kind='piece',health=100,prefab='Resources/construction/wall_wood.prefab',position=(0,0,0),yaw=0)
            world=NS(entities={3:w},wall_cells={(0,0):{3}},wall_index_epoch=1)
            f=NS(net_id=1,server=NS(world=world,doors={},door_last={}))
            results[name]=SessPart2.ac_wall_cross(f,(0,0,-2),(0,0,2),100.) and not SessPart2.ac_wall_cross(f,(4,0,-2),(4,0,2),100.)
        elif name=='speed':
            # Gross untrusted movement must be rejected, not accepted due to a gap.
            flags,p=_probe_move((200.,0.,0.),2.5)
            results[name]=p._ac_wall_reject and p._ac_rollback_position==(0.,0.,0.) and not flags
        elif name=='jump':
            from movement_guard import check_flight
            p=NS(server=NS(world=NS(terrain=NS(height=lambda x,z:0.))))
            check_flight(p,(0.,0.,0.),(0.,0.,0.),100.,.3,0)
            check_flight(p,(0.,0.,0.),(0.,3.,0.),100.3,.3,4)
            r=check_flight(p,(0.,3.,0.),(0.,5.,0.),100.9,.6,4)
            results[name]=bool(r and r[0]=='jumphack')
        elif name=='head':results[name]=HEAD_HITBOXES==(2,)
        else:raise ValueError('Use all|wall|speed|jump|head')
    return results
