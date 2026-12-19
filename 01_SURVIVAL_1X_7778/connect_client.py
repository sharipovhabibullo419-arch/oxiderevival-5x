"""Ask the running client to connect using its normal NetworkManager."""
import threading
from pathlib import Path
import frida

def main():
    device = frida.get_usb_device(timeout=10)
    app = next(a for a in device.enumerate_applications()
               if a.identifier == 'com.catsbit.oxidesurvivalislans' and a.pid)
    session = device.attach(app.pid)
    done = threading.Event()
    script = session.create_script('''
      const mod = Process.getModuleByName('libil2cpp.so');
      const start = new NativeFunction(mod.base.add(0x1943a18), 'void', ['pointer', 'pointer'], {traps: 'all'});
      const title = new NativeFunction(mod.base.add(0x1d58ae8), 'pointer', ['pointer'], {traps: 'all'});
      const setTitle = new NativeFunction(mod.base.add(0x1d58b50), 'void', ['pointer', 'pointer']);
      const stringNew = new NativeFunction(mod.getExportByName('il2cpp_string_new'), 'pointer', ['pointer']);
      const fieldFind = new NativeFunction(mod.getExportByName('il2cpp_class_get_field_from_name'), 'pointer', ['pointer', 'pointer']);
      const parent = new NativeFunction(mod.getExportByName('il2cpp_class_get_parent'), 'pointer', ['pointer']);
      const fieldSet = new NativeFunction(mod.getExportByName('il2cpp_field_set_value_object'), 'void', ['pointer', 'pointer', 'pointer']);
      let used = false;
      const hook = Interceptor.attach(mod.base.add(0x1943b5c), {
        onEnter(args) {
          if (used) return;
          used = true;
          try {
            setTitle(stringNew(Memory.allocUtf8String('139632')), ptr(0));
            let klass = args[0].readPointer();
            let field = ptr(0);
            const label = Memory.allocUtf8String('networkAddress');
            while (!klass.isNull() && field.isNull()) {
              field = fieldFind(klass, label);
              klass = parent(klass);
            }
            if (field.isNull()) throw new Error('networkAddress field not found');
            const value = stringNew(Memory.allocUtf8String('127.0.0.1'));
            fieldSet(args[0], field, value);
            const t = title(ptr(0));
            send({title: t.isNull() ? null : t.add(20).readUtf16String(t.add(16).readS32())});
            start(args[0], ptr(0));
            setTimeout(() => send({started: true}), 500);
          } catch(e) { send({error: String(e)}); }
        }
      });
    ''')
    def received(msg, data):
        print(msg, flush=True)
        payload = msg.get('payload', {})
        if isinstance(payload, dict) and ('started' in payload or 'error' in payload):
            done.set()
    script.on('message', received)
    script.load()
    try:
        if not done.wait(30):
            raise SystemExit('No Unity LateUpdate within 30 seconds; bring the game to the foreground.')
    finally:
        session.detach()

if __name__ == '__main__':
    main()
