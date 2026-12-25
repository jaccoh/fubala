import { useEffect, useState } from "react";

import { Sidebar } from "@/components/Sidebar";
import { BoardView } from "@/components/BoardView";
import { ProjectsView } from "@/components/ProjectsView";
import { SettingsView } from "@/components/SettingsView";
import { SignInView } from "@/components/SignInView";
import { useStore } from "@/store";
import { InitErrorBanner } from "@/components/InitErrorBanner";
import { isUnauthorized } from "@/api";
import { startUrlSync } from "@/urlSync";

export default function App() {
  const init = useStore((s) => s.init);
  const view = useStore((s) => s.view);
  const initErrors = useStore((s) => s.initErrors);
  const authRequired = useStore((s) => s.authRequired);
  const [signingIn, setSigningIn] = useState(false);

  useEffect(() => {
    init().catch((e) => {
      // expected while signed out: the gate is already on screen
      if (isUnauthorized(e)) return;
      console.error("init failed:", e);
    });
  }, [init]);

  // The URL writer installs once init's applyLocation has set urlRestored.
  useEffect(() => startUrlSync(useStore, window), []);

  // Signed-out remote browser: no shell, no SSE streams — just the gate.
  if (authRequired) return <SignInView />;

  if (signingIn) return <SignInView onCancel={() => setSigningIn(false)} />;

  return (
    <div className="flex h-full">
      <Sidebar onSignIn={() => setSigningIn(true)} />
      <div className="flex min-w-0 flex-1 flex-col">
      <InitErrorBanner errors={initErrors} />
      <main className="flex min-h-0 min-w-0 flex-1 flex-col">
        {view === "projects" ? (
          <ProjectsView />
        ) : view === "settings" ? (
          <SettingsView />
        ) : (
          <BoardView />
        )}
      </main>
      </div>
    </div>
  );
}
