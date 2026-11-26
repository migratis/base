import { useEffect } from 'react'
import { lazyWithRetry } from "./common/tools/lazyWithRetry";
import { Routes, Route, Navigate, useLocation } from "react-router-dom";
import "./App.scss";
import 'react-toastify/dist/ReactToastify.css';
import { Layout as Public, Layout as Private } from './common/components/Layout';
import { SUPPORT, SUBSCRIPTION, USER, COOKIE, CONTACT } from './settings';
// Namespace import on purpose: `moduleHome` is written by the installer's
// registry rebuild, and a deployment whose registry predates it would fail
// `CI=true npm run build` on a missing named export rather than simply keeping
// its own Home page.
import * as moduleRegistry from './module_registry';
import { applyTheme } from './common/tools/theme';

const moduleRoutes = moduleRegistry.moduleRoutes || [];
const moduleHome = moduleRegistry.moduleHome || '';
// The installed application's theme (SCOPE_artifact_reference.md@b8b5681 §4.5): the
// last installed module that declares one, `{}` otherwise. Applied to <html>
// through the same helper the sandbox uses on its application region.
const moduleTheme = moduleRegistry.moduleTheme || {};

const Home = lazyWithRetry(() => import('./common/components/Home'));
const Message = lazyWithRetry(() => import('./common/components/Message'));
const Cookies = lazyWithRetry(() => import('./common/components/Cookies'));
const Register = lazyWithRetry(() => import('./user/components/Register'));
const Invitation = lazyWithRetry(() => import('./user/components/Invitation'));
const Reset = lazyWithRetry(() => import('./user/components/Reset'));
const Password = lazyWithRetry(() => import('./user/components/Password'));
const AccountSettings = lazyWithRetry(() => import('./user/components/account/AccountSettings'));
const Subscribe = lazyWithRetry(() => import('./subscription/components/Subscribe'));
const Contact = lazyWithRetry(() => import('./support/components/Contact'));
const Tickets = lazyWithRetry(() => import('./support/components/Tickets'));
const Disclaimer = lazyWithRetry(() => import('./common/components/Disclaimer'));
const LegalNotice = lazyWithRetry(() => import('./common/components/LegalNotice'));
const RefundPolicy = lazyWithRetry(() => import('./common/components/RefundPolicy'));
// No `/licensing` route: publishing approved components under the GPL exists
// only because of the generator, and this template has no GENERATOR flag — the
// footer gates its link on the same flag, so the link and the page it opens
// cannot disagree. `common/components/Licensing.js` is mirrored from migratis
// with the rest of `common/` and stays unrouted here. Importing it anyway was
// a `no-unused-vars` warning, which `CI=true npm run build` fails on.
const Security = lazyWithRetry(() => import('./common/components/Security'));
const Status = lazyWithRetry(() => import('./common/components/Status'));
const Help = lazyWithRetry(() => import('./common/components/Help'));
const InstallerPage = lazyWithRetry(() => import('./installer/components/InstallerPage'));


const App = () => {
  useEffect(() => applyTheme(document.documentElement, moduleTheme), []);

  const location = useLocation();
  useEffect(() => {

    if (window.location.hostname.includes("dev.")) {
      const meta = document.createElement("meta");
      meta.name = "robots";
      meta.content = "noindex";
      document.head.appendChild(meta);
    }

    window.scrollTo({
      top: 0,
      left: 0,
      behaviour: "smooth"
    });

  }, [location.pathname]);

  return (
    <>
      <Routes>
        <Route element={<Public private={false}/>}>
          <Route exact path="/home" element={<Home />} />
          <Route exact path="/Message" element={<Message />} />
          { COOKIE &&
            <>
              <Route exact path="/Cookies" element={<Cookies />} />
            </>
          }
          { USER &&
            <>
              <Route exact path="/register" element={<Register />} />
              <Route exact path="/invitation" element={<Invitation />} />
              <Route exact path="/reset" element={<Reset />} />
              <Route exact path="/password" element={<Password />} />
            </>
          }
          { (CONTACT || SUPPORT) &&
            <>
              <Route exact path="/contact" element={<Contact />} />
            </>
          }
          {/* Legal & information pages — all public, all linked from the footer.
              Their prose lives in the `legal` / `info` translation namespaces,
              so a deployment fills in its own identity without touching these. */}
          <Route exact path="/disclaimer" element={<Disclaimer />} />
          <Route exact path="/legal-notice" element={<LegalNotice />} />
          <Route exact path="/refund-policy" element={<RefundPolicy />} />
          <Route exact path="/security" element={<Security />} />
          <Route exact path="/status" element={<Status />} />
          <Route exact path="/help" element={<Help />} />
          <Route exact path='/installer' element={<InstallerPage/>} />
          {moduleRoutes.map(({ path, Component }) => (
            <Route key={path} path={path} element={<Component />} />
          ))}
          {/* An installed application may claim the landing route with a
              composed page (`is_home`). The installer resolves two claims
              last-installed-wins and reports it; here there is at most one
              path, and an older registry that predates the export simply has
              none. */}
          <Route
            path={"/"}
            element={moduleHome ? <Navigate to={moduleHome} replace /> : <Home />}
          />
        </Route>
        <Route element={<Private private={true}/>}>
          { USER &&
            <>
              <Route exact path='/account' element={<AccountSettings/>} />
              {/* /profile kept as a redirect for back-compat — the account
                  hub is /account, which is where common/'s MenuLeft links. */}
              <Route exact path='/profile' element={<Navigate to="/account" replace />} />
            </>
          }
          { SUPPORT &&
            <>
              <Route exact path="/support/ticket" element={<Tickets />} />
            </>
          }
          { SUBSCRIPTION &&
            <>
              <Route exact path='/subscribe' element={<Subscribe/>} />
            </>
          }
        </Route>
      </Routes>
    </>
  );
};

export default App;
