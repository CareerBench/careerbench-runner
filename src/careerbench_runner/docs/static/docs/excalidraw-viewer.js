// Renders every <div class="excalidraw" data-scene="..."> with the official
// Excalidraw component in view-only mode. No build step: the library and React
// are loaded as ES modules from the CDN named on <html data-excalidraw-cdn>.
const targets = document.querySelectorAll(".excalidraw[data-scene]");
if (targets.length) {
  const cdn = document.documentElement.dataset.excalidrawCdn || "https://esm.sh";
  const excalidrawVersion = "0.18.0";
  const reactVersion = "19.1.0";
  const pkg = `${cdn}/@excalidraw/excalidraw@${excalidrawVersion}`;
  window.EXCALIDRAW_ASSET_PATH = `${pkg}/dist/prod/`;
  const css = document.createElement("link");
  css.rel = "stylesheet";
  css.href = `${pkg}/dist/prod/index.css`;
  document.head.appendChild(css);
  const [{ default: React }, { createRoot }, { Excalidraw }] = await Promise.all([
    import(`${cdn}/react@${reactVersion}`),
    import(`${cdn}/react-dom@${reactVersion}/client`),
    import(`${pkg}?deps=react@${reactVersion},react-dom@${reactVersion}`),
  ]);
  for (const el of targets) {
    const scene = await (await fetch(el.dataset.scene)).json();
    createRoot(el).render(
      React.createElement(Excalidraw, {
        initialData: {
          elements: scene.elements || [],
          appState: { viewBackgroundColor: "#ffffff" },
          files: scene.files || {},
          scrollToContent: true,
        },
        viewModeEnabled: true,
        zenModeEnabled: true,
        theme: "light",
        UIOptions: { canvasActions: { toggleTheme: false, loadScene: false, saveToActiveFile: false, export: false, saveAsImage: false } },
      }),
    );
  }
}
