import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, NavLink, Route, Routes, useLocation, useNavigate } from 'react-router';
import { api, setSignedOutHandler, unwrap, type ApiError, type Schemas } from './api/client';
import { Loading, PageHeading, ProblemNotice } from './components/ui';
import { useAction } from './lib/useAction';
import { useLoad } from './lib/useLoad';
import { AuditPage } from './pages/Audit';
import { CostPage } from './pages/Cost';
import { FindingPage } from './pages/Finding';
import { HomePage } from './pages/Home';
import { RunPage } from './pages/Run';
import { RunsPage } from './pages/Runs';
import { SettingsPage } from './pages/Settings';
import { SetupPage } from './pages/Setup';
import { csrfHeaders, Session } from './session';

function SignIn({ signedOut }: { signedOut: boolean }) {
  return (
    <main id="main" className="page access">
      <PageHeading title="Sign in">Sign in to ProofMerge</PageHeading>
      <p>
        {signedOut ? 'Your session ended. ' : ''}
        ProofMerge shows the repositories your GitHub account can reach through its GitHub App.
      </p>
      <p><a className="button" href="/v1/auth/github/start">Sign in with GitHub</a></p>
    </main>
  );
}

export function App() {
  const load = useLoad('session', (signal) => unwrap(api.GET('/v1/session', { signal })));
  const [signedOut, setSignedOut] = useState(false);
  useEffect(() => {
    setSignedOutHandler(() => setSignedOut(true));
    return () => setSignedOutHandler(() => {});
  }, []);

  if (load.error?.status === 401) return <SignIn signedOut={false} />;
  if (signedOut) return <SignIn signedOut />;
  if (load.error) return <Failed error={load.error} retry={load.reload} />;
  if (!load.data) {
    return (
      <main id="main" className="page">
        <PageHeading title="Loading">ProofMerge</PageHeading>
        <Loading what="your session" />
      </main>
    );
  }
  return <Shell session={load.data} onSignedOut={() => setSignedOut(true)} />;
}

function Failed({ error, retry }: { error: ApiError; retry: () => void }) {
  return (
    <main id="main" className="page">
      <PageHeading title="Unavailable">ProofMerge is unavailable</PageHeading>
      <ProblemNotice error={error} onRetry={retry} />
    </main>
  );
}

type Section = 'runs' | 'cost' | 'setup' | 'settings' | 'audit';

function sectionPath(section: Section, repoId: string): string {
  const id = encodeURIComponent(repoId);
  if (section === 'runs') return `/repos/${id}`;
  if (section === 'cost' || section === 'settings') return `/repos/${id}/${section}`;
  return `/${section}?repo_id=${id}`;
}

function Shell({ session, onSignedOut }: { session: Schemas['SessionView']; onSignedOut: () => void }) {
  const [repoId, setRepoId] = useState<string | null>(null);
  const context = useMemo(() => ({ session, setRepoId }), [session]);
  const location = useLocation();
  const navigate = useNavigate();
  const previous = useRef(location.pathname);
  const main = useRef<HTMLElement>(null);

  useEffect(() => {
    if (previous.current === location.pathname) return;
    previous.current = location.pathname;
    window.scrollTo(0, 0);
    main.current?.querySelector('h1')?.focus();
  }, [location.pathname]);

  const logout = useAction(async () => {
    await unwrap(api.POST('/v1/auth/logout', { headers: csrfHeaders(session), parseAs: 'text' }));
    onSignedOut();
  });

  const repo = session.repositories.find((item) => item.id === repoId) ?? session.repositories[0];
  const section: Section = /\/(cost|settings)$/.exec(location.pathname)?.[1] as Section | undefined
    ?? (location.pathname === '/setup' ? 'setup' : location.pathname === '/audit' ? 'audit' : 'runs');
  const sections: [Section, string][] = repo?.role === 'finance'
    ? [['cost', 'Cost']]
    : [['runs', 'Runs'], ['cost', 'Cost'], ['setup', 'Setup'],
      ...(repo?.role === 'owner' ? [['settings', 'Settings'], ['audit', 'Audit']] as [Section, string][] : [])];

  return (
    <Session.Provider value={context}>
      <a className="skip" href="#main">Skip to content</a>
      <header className="top">
        <Link className="brand" to="/">
          <svg width="32" height="32" viewBox="0 0 32 32" fill="none" aria-hidden="true">
            <rect width="32" height="32" rx="10" fill="#5238d5" />
            <path d="M9 8v16M9 19c0-7 14-1 14-11" stroke="white" strokeWidth="2.3" />
            <circle cx="9" cy="8" r="3" fill="white" /><circle cx="9" cy="24" r="3" fill="white" />
            <circle cx="23" cy="8" r="3.4" fill="#64f6da" />
          </svg>
          ProofMerge</Link>
        {repo ? (
          <>
            <select
              aria-label="Repository"
              value={repo.id}
              onChange={(event) => {
                const next = session.repositories.find((item) => item.id === event.target.value)!;
                setRepoId(next.id);
                const restricted = section === 'settings' || section === 'audit';
                const destination = restricted && next.role !== 'owner' ? 'runs' : section;
                void navigate(sectionPath(next.role === 'finance' ? 'cost' : destination, next.id));
              }}
            >
              {session.repositories.map((item) => <option key={item.id} value={item.id}>{item.full_name}</option>)}
            </select>
            <nav aria-label="Repository">
              {sections.map(([name, label]) => (
                <NavLink key={name} to={sectionPath(name, repo.id)} end>{label}</NavLink>
              ))}
            </nav>
          </>
        ) : null}
        <span className="user">
          {session.user.login}
          <button type="button" className="plain" disabled={logout.busy} onClick={() => void logout.start()}>
            Sign out
          </button>
        </span>
      </header>
      <main id="main" className="page" ref={main} tabIndex={-1}>
        {logout.error ? <ProblemNotice error={logout.error} /> : null}
        <Routes>
          <Route path="/" element={<HomePage />} />
          <Route path="/setup" element={<SetupPage />} />
          <Route path="/audit" element={<AuditPage />} />
          <Route path="/repos/:id" element={<RunsPage />} />
          <Route path="/repos/:id/cost" element={<CostPage />} />
          <Route path="/repos/:id/settings" element={<SettingsPage />} />
          <Route path="/runs/:id" element={<RunPage />} />
          <Route path="/runs/:id/findings/:key" element={<FindingPage />} />
          <Route
            path="*"
            element={
              <>
                <PageHeading title="Not found">Page not found</PageHeading>
                <p><Link to="/">Go to your repositories</Link></p>
              </>
            }
          />
        </Routes>
      </main>
    </Session.Provider>
  );
}
