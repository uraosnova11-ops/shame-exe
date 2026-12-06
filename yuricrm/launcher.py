"""Native Линия window. The HTTP service is private to this process."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback
import json
import urllib.parse
import shutil

if '--smoke' not in sys.argv:
    os.environ.setdefault('YURI_PORT','0')

import app


class SiteBridge:
    """One visible, user-controlled browser; inspect its current website only."""
    def __init__(self):
        self.browser = None

    def open_browser(self):
        if self.browser is None:
            import webview
            self.browser = webview.create_window('Линия — браузер', 'https://yandex.ru/maps/',
                                                 width=1050, height=800, min_size=(390,600))
        return {'ok': True}

    def open_website(self, url):
        url=app.safe_url(str(url).strip())
        if self.browser is None:
            import webview
            self.browser = webview.create_window('Линия — сайт компании', url,
                                                 width=1050, height=800, min_size=(390,600))
        else:
            self.browser.load_url(url)
        return {'ok': True}

    def logout(self):
        # Remove the dedicated WebView2 profile on the next launch, after all handles close.
        (app.DATA/'clear-browser-profile').write_text('1',encoding='ascii')
        if self.browser:
            self.browser.destroy()
            self.browser=None
        return {'ok':True,'restart_required':True}

    def analyze_current(self, name, city, category):
        if not self.browser:
            raise ValueError('Откройте сайт в браузере приложения')
        script=r"""(() => {
          const visible=e=>e.getBoundingClientRect().width>0;
          const links=[...document.querySelectorAll('a[href]')].filter(visible);
          const descriptions=[...document.querySelectorAll('h2,h3,main p,article,section,[itemprop="price"]')].map(e=>e.innerText).join(' ');
          return {url:location.href,title:document.title,width:innerWidth,
            scroll_width:document.documentElement.scrollWidth,
            services_missing:(document.body?.innerText||'').length<500 && !/(услуги|стоимость|прайс|цены|стрижка|окрашивание|ремонт|меню|₽)/i.test(descriptions),
            contact_links:links.filter(a=>/^(tel:|mailto:)/.test(a.href)).length,
            visible_links:links.length,text_length:(document.body?.innerText||'').length};
        })()"""
        desktop=self.browser.evaluate_js(script)
        url=str(desktop.get('url',''))
        host=urllib.parse.urlparse(url).hostname or ''
        if not url.startswith(('https://','http://')) or host in ('yandex.ru','2gis.ru') or host.endswith(('.yandex.ru','.2gis.ru')):
            raise ValueError('Сначала перейдите на официальный сайт компании')
        width,height=self.browser.width,self.browser.height
        try:
            self.browser.resize(390,844)
            mobile=self.browser.evaluate_js(script)
        finally:
            self.browser.resize(width,height)
        observations={**desktop,'services_missing_mobile':mobile.get('services_missing'),
          'mobile_width':mobile.get('width'),'mobile_scroll_width':mobile.get('scroll_width'),
          'mobile_overflow':mobile.get('scroll_width',0)>mobile.get('width',0)+3}
        with app.db() as c:
            result=app.save_manual_site(c,str(name),str(city),str(category),url,observations=observations)
            if not result.get('rejected'):
                try:
                    import System
                    from System.IO import MemoryStream
                    from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
                    stream=MemoryStream(); tasks=[]
                    def capture():
                        tasks.append(self.browser.native.webview.CoreWebView2.CapturePreviewAsync(
                          CoreWebView2CapturePreviewImageFormat.Png,stream))
                    self.browser.native.Invoke(System.Action(capture))
                    if tasks and tasks[0].Wait(15000):
                        folder=app.DATA/'evidence';folder.mkdir(exist_ok=True)
                        filename=f"{result['id']}-desktop.png"
                        (folder/filename).write_bytes(bytes(stream.ToArray()))
                        row=c.execute('SELECT analysis FROM companies WHERE id=?',(result['id'],)).fetchone()
                        analysis=json.loads(row['analysis']);analysis['details']['screenshot']='/evidence/'+filename
                        c.execute('UPDATE companies SET analysis=? WHERE id=?',(json.dumps(analysis,ensure_ascii=False),result['id']))
                except Exception as exc:
                    app.event(c,'screenshot_failed',str(exc)[:300])
        return result


def ensure_webview_runtime():
    """Install the bundled Microsoft x64 offline runtime for this Windows user if needed."""
    import winreg
    product=r'{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    locations=((winreg.HKEY_LOCAL_MACHINE,rf'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{product}'),
               (winreg.HKEY_CURRENT_USER,rf'Software\Microsoft\EdgeUpdate\Clients\{product}'))
    def installed():
        for hive,path in locations:
            try:
                with winreg.OpenKey(hive,path) as key:
                    version=winreg.QueryValueEx(key,'pv')[0]
                    if version and version!='0.0.0.0': return True
            except OSError: pass
        return False
    if installed(): return
    path=Path(getattr(sys,'_MEIPASS',Path(__file__).resolve().parent))/'MicrosoftEdgeWebView2RuntimeInstallerX64.exe'
    if not path.exists(): raise RuntimeError('В комплекте отсутствует компонент WebView2. Скачайте полную версию YuriCRM.')
    try:
        subprocess.run([str(path),'/silent','/install'],check=False,timeout=300,
                       creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise RuntimeError('Не удалось установить встроенный компонент WebView2. Проверьте права учётной записи Windows.') from exc
    if not installed(): raise RuntimeError('Windows не завершила установку WebView2. Перезагрузите компьютер и запустите YuriCRM снова.')


def main():
    server=app.run_server()
    thread=threading.Thread(target=server.serve_forever,name='Liniya-HTTP',daemon=True)
    thread.start()
    try:
        if '--smoke' in sys.argv:
            thread.join()
            return
        ensure_webview_runtime()
        marker=app.DATA/'clear-browser-profile'
        profile=app.DATA/'browser-profile'
        if marker.exists():
            if profile.exists(): shutil.rmtree(profile)
            marker.unlink()
        if '--gui-smoke' in sys.argv:
            (app.DATA/'gui-smoke-ok.txt').unlink(missing_ok=True)
            (app.DATA/'Liniya-window.png').unlink(missing_ok=True)
            (app.DATA/'gui-error.txt').unlink(missing_ok=True)
        import webview
        url=f'http://127.0.0.1:{server.server_address[1]}/'
        bridge=SiteBridge()
        window=webview.create_window('Линия — поиск клиентов',url,width=1320,height=860,
                                     min_size=(880,620),background_color='#f5f7f8',js_api=bridge,
                                     text_select=True,confirm_close=False)
        if '--gui-smoke' in sys.argv:
            (app.DATA/'gui-phase.txt').write_text('window-created',encoding='utf-8')
        def gui_smoke():
            if '--gui-smoke' in sys.argv:
                (app.DATA/'gui-phase.txt').write_text('callback-started',encoding='utf-8')
            if '--gui-smoke' not in sys.argv: return
            exit_code=1
            try:
                ready=False
                diagnostic=''
                for _ in range(60):
                    try:
                        result=window.evaluate_js("""(() => { try {
                          if (!document.querySelector('.nav-item') && typeof desktopInit === 'function') desktopInit();
                          return {ready: document.querySelectorAll('.nav-item').length === 4,
                                  state: document.readyState, url: location.href,
                                  text: (document.body?.innerText || '').slice(0, 500)};
                        } catch (e) { return {ready:false,error:String(e && (e.stack || e))}; } })()""")
                        ready=bool(result and result.get('ready'))
                        diagnostic=str(result)
                        if ready: break
                    except Exception: pass
                    time.sleep(.5)
                if not ready: raise RuntimeError('Главные экраны не открылись во встроенном окне: '+diagnostic)
                screens=window.evaluate_js("['companies','analysis','demos','settings'].every(k => { navigate(k); return document.querySelector('.page.active').dataset.page === k })")
                if not screens: raise RuntimeError('Не все экраны приложения доступны')
                window.evaluate_js("navigate('companies')")
                active=window.evaluate_js("Array.from(document.querySelectorAll('.nav-item.active')).map(el=>el.dataset.target).join(',')")
                if active!='companies': raise RuntimeError('Боковое меню не переключилось на компании')
                # Exercise a real website through the packaged window and verify persistence.
                bridge.open_website('https://www.mastercuts.ru/')
                for _ in range(60):
                    try:
                        current=bridge.browser.evaluate_js('location.href')
                        if current and 'mastercuts.ru' in current and bridge.browser.evaluate_js('document.readyState')=='complete': break
                    except Exception: pass
                    time.sleep(.5)
                if 'mastercuts.ru' not in (bridge.browser.get_current_url() or ''):
                    raise RuntimeError('Сайт не открылся в окне: '+str(bridge.browser.get_current_url()))
                result=bridge.analyze_current('Мастерская','Калуга','Барбершоп')
                if not result.get('findings') or not result.get('id'):
                    raise RuntimeError('Реальный сайт не дал подтверждённый отчёт')
                with app.db() as c:
                    saved=c.execute('SELECT analysis,draft_message FROM companies WHERE id=?',(result['id'],)).fetchone()
                    if not saved or 'Мастерская' not in saved['draft_message']:
                        raise RuntimeError('Отчёт и сообщение не сохранились')
                bridge.browser.destroy();bridge.browser=None
                time.sleep(.8)  # Let WebView2 paint after the navigation test.
                # Capture the actual rendered WebView2 surface inside the native window.
                import System
                from System.IO import MemoryStream
                from Microsoft.Web.WebView2.Core import CoreWebView2CapturePreviewImageFormat
                stream=MemoryStream();tasks=[]
                def capture():
                    tasks.append(window.native.webview.CoreWebView2.CapturePreviewAsync(
                        CoreWebView2CapturePreviewImageFormat.Png,stream))
                window.native.Invoke(System.Action(capture))
                if not tasks or not tasks[0].Wait(15000): raise RuntimeError('Не удалось снять изображение встроенного окна')
                png=bytes(stream.ToArray())
                if not png.startswith(b'\x89PNG') or len(png)<10000: raise RuntimeError('Встроенное окно вернуло пустой снимок')
                (app.DATA/'Liniya-window.png').write_bytes(png)
                (app.DATA/'gui-smoke-ok.txt').write_text('Встроенное окно и интерфейс открыты',encoding='utf-8')
                exit_code=0
                time.sleep(2)
            except Exception:
                (app.DATA/'gui-error.txt').write_text(traceback.format_exc(),encoding='utf-8')
            finally:
                window.destroy()
                # PyWebView can keep its WinForms message loop alive after the
                # window has been destroyed on a headless Actions desktop.
                # This branch is used only by the packaged-EXE smoke test;
                # the PNG and success marker above prove that the real WebView
                # rendered and all screens were reachable before we exit.
                time.sleep(.5)
                os._exit(exit_code)
        if '--gui-smoke' in sys.argv:
            (app.DATA/'gui-phase.txt').write_text('starting-webview',encoding='utf-8')
        webview.start(gui_smoke,gui='edgechromium',debug=False,
                      private_mode=False,storage_path=str(app.DATA/'browser-profile'))
        if '--gui-smoke' in sys.argv and not (app.DATA/'gui-smoke-ok.txt').exists():
            detail=(app.DATA/'gui-error.txt').read_text(encoding='utf-8') if (app.DATA/'gui-error.txt').exists() else ''
            raise RuntimeError('Встроенный интерфейс не прошёл проверку. '+detail)
    finally:
        app.STOP.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        app.DATA.mkdir(parents=True,exist_ok=True)
        frames='\n'.join(f'{f.filename}:{f.lineno} in {f.name}' for f in traceback.extract_tb(exc.__traceback__))
        (app.DATA/'startup-error.txt').write_text(f'{type(exc).__name__}: {exc}\n{frames}',encoding='utf-8')
        if '--smoke' not in sys.argv and '--gui-smoke' not in sys.argv:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None,
                'Не удалось открыть окно Линия. Проверьте, что Microsoft Edge WebView2 установлен, и повторите запуск. Подробности: %LOCALAPPDATA%\\YuriCRM\\startup-error.txt',
                'Линия — ошибка запуска',0x10)
        sys.exit(1)


