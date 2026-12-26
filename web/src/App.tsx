import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { Layout } from "./components/Layout";
import { KeyProvider } from "./context/KeyContext";
import { GalleryDetailPage } from "./pages/GalleryDetailPage";
import { GalleryPage } from "./pages/GalleryPage";
import { HomePage } from "./pages/HomePage";
import { NotFoundPage } from "./pages/NotFoundPage";
import { PermalinkPage } from "./pages/PermalinkPage";
import { ReportPage } from "./pages/ReportPage";
import { SettingsPage } from "./pages/SettingsPage";
import { TrustPage } from "./pages/TrustPage";

export function createQueryClient() {
  return new QueryClient({
    defaultOptions: {
      queries: {
        refetchOnWindowFocus: false,
      },
    },
  });
}

const defaultQueryClient = createQueryClient();

export function AppRoutes() {
  return (
    <Layout>
      <Routes>
        <Route path="/" element={<HomePage />} />
        <Route path="/report/:id" element={<ReportPage />} />
        <Route path="/gallery" element={<GalleryPage />} />
        <Route path="/gallery/:slug" element={<GalleryDetailPage />} />
        <Route path="/r/:id" element={<PermalinkPage />} />
        <Route path="/settings" element={<SettingsPage />} />
        <Route path="/trust" element={<TrustPage />} />
        <Route path="*" element={<NotFoundPage />} />
      </Routes>
    </Layout>
  );
}

export function App() {
  return (
    <QueryClientProvider client={defaultQueryClient}>
      <KeyProvider>
        <BrowserRouter>
          <AppRoutes />
        </BrowserRouter>
      </KeyProvider>
    </QueryClientProvider>
  );
}
