const API_URL = process.env.NEXT_PUBLIC_API_URL || '';

export function getCsrfToken(): string {
  if (typeof document === 'undefined') return '';
  const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]*)/);
  return match ? decodeURIComponent(match[1]) : '';
}

// Returns a CSRF token, fetching one first if the cookie is not set yet.
// An empty X-CSRFToken header makes Django reject the request ("incorrect length").
export async function ensureCsrfToken(): Promise<string> {
  const existing = getCsrfToken();
  if (existing) return existing;
  const res = await fetch(`${API_URL}/api/auth/csrf/`, { credentials: 'include' });
  if (!res.ok) throw new Error(`Could not get CSRF token (${res.status})`);
  const data = await res.json().catch(() => ({}));
  return getCsrfToken() || data.csrfToken || '';
}

async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const method = (options.method || 'GET').toUpperCase();
  const csrfHeader: Record<string, string> =
    method === 'GET' || method === 'HEAD' ? {} : { 'X-CSRFToken': await ensureCsrfToken() };
  const res = await fetch(`${API_URL}${path}`, {
    ...options,
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      ...csrfHeader,
      ...options.headers,
    },
  });

  if (!res.ok) {
    const error = await res.json().catch(() => ({ error: 'Request failed' }));
    throw new Error(error.error || error.detail || 'Request failed');
  }

  if (res.status === 204) return undefined as T;
  return res.json();
}

// User
export interface User {
  id: string;
  name: string;
  email: string;
  role: 'user' | 'admin' | 'developer';
  image: string | null;
  created_at: string;
}

export async function getMe() {
  return request<User>('/api/users/me/');
}

// Pair codes
export async function generatePairCode() {
  return request<{ code: string; expires_at: string }>('/api/pair/generate/', {
    method: 'POST',
  });
}

export async function joinPairCode(code: string) {
  return request<{
    connectionId: string;
    connectedWith: { id: string; name: string; email: string; image: string | null };
  }>('/api/pair/join/', {
    method: 'POST',
    body: JSON.stringify({ code }),
  });
}

// Connections
export interface Connection {
  id: string;
  user_a: string;
  user_b: string;
  other_id: string;
  other_name: string;
  other_email: string;
  other_image: string | null;
  active: boolean;
  created_at: string;
}

export interface SharedVideo {
  id: string;
  uploader_id: string;
  uploader_name?: string;
  connection_id: string;
  file_path: string;
  file_name: string;
  file_size: number | null;
  mime_type: string | null;
  type: 'recorded' | 'live';
  thumbnail_path: string | null;
  duration_seconds: number | null;
  processed: boolean;
  detection_results: unknown | null;
  created_at: string;
}

export interface ConnectionDetail extends Connection {
  videos: SharedVideo[];
}

export async function getConnections() {
  return request<Connection[]>('/api/connections/');
}

export async function getConnection(id: string) {
  return request<ConnectionDetail>(`/api/connections/${id}/`);
}

export async function endConnection(id: string) {
  return request<{ success: boolean }>(`/api/connections/${id}/`, {
    method: 'DELETE',
  });
}

// Videos
export async function getVideos() {
  return request<SharedVideo[]>('/api/videos/');
}

export async function getVideo(id: string) {
  return request<SharedVideo>(`/api/videos/${id}/`);
}

// Live sessions
export interface LiveSession {
  id: string;
  connection_id: string;
  started_by_id: string;
  other_name: string;
  started_at: string;
  active: boolean;
}

export async function startLiveSession(connectionId: string) {
  return request<{ sessionId: string }>('/api/live/start/', {
    method: 'POST',
    body: JSON.stringify({ connectionId }),
  });
}

export async function endLiveSession(sessionId: string) {
  return request<{ success: boolean }>('/api/live/end/', {
    method: 'POST',
    body: JSON.stringify({ sessionId }),
  });
}

export async function getActiveSessions() {
  return request<LiveSession[]>('/api/live/active/');
}

// Admin
export interface AdminUser {
  id: string;
  name: string;
  email: string;
  role: 'user' | 'admin' | 'developer';
  image: string | null;
  created_at: string;
  email_verified: boolean;
  is_active: boolean;
}

export interface AdminStats {
  totalUsers: number;
  activeConnections: number;
  totalVideos: number;
  activeSessions: number;
}

export async function getAdminUsers() {
  return request<AdminUser[]>('/api/admin/users/');
}

export async function updateUserRole(userId: string, role: string) {
  return request<{ success: boolean }>(`/api/admin/users/${userId}/role/`, {
    method: 'PATCH',
    body: JSON.stringify({ role }),
  });
}

export async function deleteUser(userId: string) {
  return request<{ success: boolean }>(`/api/admin/users/${userId}/`, {
    method: 'DELETE',
  });
}

export async function getAdminStats() {
  return request<AdminStats>('/api/admin/stats/');
}

// Developer
export async function getDevVideos() {
  return request<SharedVideo[]>('/api/dev/videos/');
}

// Field / Camera
export interface Camera {
  id: string;
  name: string;
  token: string;
  source: 'browser' | 'rtsp';
  rtsp_url: string;
  end: 'none' | 'end_a' | 'end_b';
  court_mode: 'singles' | 'doubles';
  calib_method: 'manual' | 'auto' | 'segmentation';
  active: boolean;
  online: boolean;
  overlays: Record<string, boolean>;
  detector: Record<string, number>;
  calibration_data: unknown | null;
}

export async function getCameras() {
  return request<{ cameras: Camera[]; active_id: string | null; match_id: string | null }>(
    '/api/field/cameras/'
  );
}

export async function createCamera(data: { name: string; source?: string; rtsp_url?: string; end?: string }) {
  return request<Camera>('/api/field/cameras/', {
    method: 'POST',
    body: JSON.stringify(data),
  });
}

/** Switch live overlay layers (court, person, racket, ball, tracked, stats, pose, strokes). */
export async function setCameraOverlays(id: string, overlays: Record<string, boolean>) {
  return request<{ id: string; overlays: Record<string, boolean> }>(`/api/field/cameras/${id}/overlays/`, {
    method: 'POST',
    body: JSON.stringify(overlays),
  });
}

export async function updateCamera(id: string, data: Partial<Camera>) {
  return request<Camera>(`/api/field/cameras/${id}/`, {
    method: 'PATCH',
    body: JSON.stringify(data),
  });
}

export async function deleteCamera(id: string) {
  return request<{ ok: boolean }>(`/api/field/cameras/${id}/`, {
    method: 'DELETE',
  });
}

export async function activateCamera(id: string) {
  return request<Camera>(`/api/field/cameras/${id}/activate/`, {
    method: 'POST',
  });
}

export async function getFieldHealth() {
  return request<{
    ok: boolean;
    active_id: string | null;
    match_id: string | null;
    camera_count: number;
    auth_enabled: boolean;
  }>('/api/field/health/');
}

// Games: a pair schedules a game; each player films one end with their phone.
export type GameEnd = 'end_a' | 'end_b';
/** 'pending' is an invite the partner has not accepted yet; 'declined' is one they turned down. */
export type GameStatus = 'pending' | 'declined' | 'scheduled' | 'live' | 'completed' | 'cancelled';
export type AnalysisStatus = 'none' | 'running' | 'done' | 'failed';
/** Live: off | recording | paused. Over: saved | none. */
export type RecordingState = 'off' | 'recording' | 'paused' | 'saved' | 'none';

export interface UserBrief {
  id: string;
  name: string;
  email: string;
}

export interface CameraSlotState {
  id: string;
  online: boolean;
  active: boolean;
  fps?: number | null;
  calibrated?: boolean;
  calib_method?: string | null;
  reproj_error_cm?: number | null;
  /** A developer is calibrating: cameras run, nothing is recorded. */
  preview?: boolean;
  missing?: boolean;
  /** An uploaded file, not a live camera: calibrate it on a frame in the annotator. */
  uploaded?: boolean;
}

export interface GameEndSlot {
  user: UserBrief | null;
  camera: CameraSlotState | null;
}

export interface AnalysisReport {
  camera_id?: string;
  calibrated?: boolean;
  error?: string;
  total_frames?: number;
  fps?: number;
  ball_tracking?: {
    tracked_frames: number;
    coverage_pct: number;
    avg_speed_kmh: number;
    max_speed_kmh: number;
    rally_strokes: number;
  };
  line_calling?: {
    total_bounces: number;
    in_calls: number;
    out_calls: number;
    doubt_zone_calls: number;
    bounces?: AnalysisBounce[];
  };
  fault_events?: AnalysisFault[];
  /** Keyed by tracker label, e.g. "P1 (NEAR)". */
  players?: Record<string, PlayerMovement>;
  strokes?: {
    enabled: boolean;
    experimental?: boolean;
    count: number;
    by_player: Record<string, StrokeMix>;
  };
  foot_faults?: unknown[];
  service_faults?: unknown[];
  /** Frame range actually analysed (absolute frames of the recording). */
  segment?: { start_frame: number; end_frame: number; start_s: number; end_s: number };
}

export interface PlayerMovement {
  player_id: number;
  court_half: 'near' | 'far';
  distance_m: number;
  max_speed_kmh: number;
  avg_moving_speed_kmh?: number;
  sprint_count?: number;
  work_rest_ratio?: number | null;
  lateral_pct?: number;
  fatigue_slope_kmh_per_min?: number | null;
}

export interface StrokeMix {
  forehand: number;
  backhand: number;
  overhead: number;
  two_handed_backhand: number;
  run_around_forehand: number;
  forehand_pct: number;
}

export interface AnalysisBounce {
  frame_idx: number;
  call: 'IN' | 'OUT' | string;
  is_in: boolean;
  in_doubt_zone: boolean;
  abs_margin_cm: number;
  speed_kmh: number;
}

export interface AnalysisFault {
  frame_idx: number;
  fault_type: string;
  status: string;
  reason?: string;
}

/** A developer-marked time range of one end's recording. */
export interface VideoSegment {
  id: string;
  end: GameEnd;
  label: string;
  start_s: number;
  end_s: number;
}

export interface SegmentReport extends AnalysisReport {
  end: GameEnd;
  label: string;
  start_s: number;
  end_s: number;
  finished_at?: string;
}

export interface GameAnalysis {
  error?: string;
  finished_at?: string;
  /** Set when the last analysis was cancelled (finished runs are kept). */
  cancelled_at?: string;
  cameras?: Partial<Record<GameEnd | string, AnalysisReport>>;
  segments?: Record<string, SegmentReport>;
}

export interface Game {
  id: string;
  title: string;
  connection: string;
  scheduled_at: string;
  court_mode: 'singles' | 'doubles';
  status: GameStatus;
  /** Who sent the current invite (creator, or whoever last rescheduled). */
  proposed_by: UserBrief | null;
  /** True when this is an invite I have to accept or decline. */
  awaiting_me: boolean;
  partner: UserBrief | null;
  ends: Record<GameEnd, GameEndSlot>;
  my_end: GameEnd | null;
  my_camera: { id: string; token: string | null } | null;
  started_at: string | null;
  ended_at: string | null;
  analysis_status: AnalysisStatus;
  analysis: GameAnalysis | null;
  /** Per-person stats once someone has said who is who on the replay. */
  player_stats: GameStats | null;
  /** Data-collection game: a developer starts, pauses and resumes the recording. */
  dev_mode: boolean;
  /** Set when a developer rolled this game into a next one on the same cameras. */
  next_game_id: string | null;
  recording_state: RecordingState;
  created_at: string;
}

export async function getGames(params: { connection?: string; upcoming?: boolean } = {}) {
  const q = new URLSearchParams();
  if (params.connection) q.set('connection', params.connection);
  if (params.upcoming) q.set('upcoming', '1');
  const qs = q.toString();
  return request<Game[]>(`/api/games/${qs ? `?${qs}` : ''}`);
}

export async function getGame(id: string) {
  return request<Game>(`/api/games/${id}/`);
}

export async function scheduleGame(data: {
  connection_id: string;
  scheduled_at: string;
  court_mode: 'singles' | 'doubles';
  title?: string;
  dev_mode?: boolean;
}) {
  return request<Game>('/api/games/', { method: 'POST', body: JSON.stringify(data) });
}

export async function cancelGame(id: string) {
  return request<Game>(`/api/games/${id}/`, { method: 'DELETE' });
}

export async function acceptGame(id: string) {
  return request<Game>(`/api/games/${id}/accept/`, { method: 'POST' });
}

export async function declineGame(id: string) {
  return request<Game>(`/api/games/${id}/decline/`, { method: 'POST' });
}

export async function claimGameEnd(id: string, end: GameEnd) {
  return request<Game>(`/api/games/${id}/camera/`, { method: 'POST', body: JSON.stringify({ end }) });
}

export async function releaseGameEnd(id: string) {
  return request<Game>(`/api/games/${id}/camera/`, { method: 'DELETE' });
}

export async function startGame(id: string) {
  return request<Game>(`/api/games/${id}/start/`, { method: 'POST' });
}

export async function stopGame(id: string) {
  return request<Game>(`/api/games/${id}/stop/`, { method: 'POST' });
}

// Developer view of games
export interface DevGame {
  id: string;
  title: string;
  scheduled_at: string;
  court_mode: 'singles' | 'doubles';
  status: GameStatus;
  players: (UserBrief | null)[];
  ends: Record<GameEnd, GameEndSlot>;
  match_id: string;
  recording_id: string;
  recorded: number;
  /** Which recordings exist per end (completed games only). */
  videos: Partial<Record<GameEnd, Record<VideoKind, boolean>>>;
  segments: VideoSegment[];
  /** Scheduled games: why a developer can't start it yet ([] = both phones online, ready). */
  start_blockers: string[] | null;
  started_at: string | null;
  ended_at: string | null;
  analysis_status: AnalysisStatus;
  analysis: GameAnalysis | null;
  /** Per-person stats once someone has said who is who on the replay. */
  player_stats: GameStats | null;
  /** Data-collection game: a developer starts, pauses and resumes the recording. */
  dev_mode: boolean;
  /** Set when a developer rolled this game into a next one on the same cameras. */
  next_game_id: string | null;
  recording_state: RecordingState;
  created_at: string;
  /** The recording was uploaded, not filmed live. */
  uploaded: boolean;
  sync: GameSync | Record<string, never>;
  /** Live progress while analysis_status is 'running'; {stale: true} when the job died (server restart). */
  analysis_progress?: AnalysisProgress | { stale: true } | null;
}

/** offset_s = start of End B's video minus start of End A's video (seconds). */
export interface GameSync {
  offset_s: number;
  source: 'manual' | 'frame_timestamps' | 'recorded_at';
  confirmed: boolean;
  updated_by?: string;
  updated_at?: string;
}

export interface EndTiming {
  camera_id: string;
  frames: number | null;
  fps: number | null;
  duration_s: number | null;
  file_name: string | null;
  start_at: string | null;
  start_source: 'frame_timestamps' | 'quicktime_creationdate' | 'mvhd' | 'manual' | null;
  timestamps: boolean;
  measured_fps?: number | null;
  drift_s?: number | null;
  gap_count?: number;
  gaps?: { after_frame: number; gap_s: number }[];
}

export interface SyncState {
  sync: GameSync | Record<string, never>;
  suggested: { offset_s: number | null; source: GameSync['source'] | null; detail: string };
  ends: Record<GameEnd, EndTiming | null>;
  uploaded: boolean;
}

export interface PlayerPair {
  id: string;
  players: (string | null)[];
}

export async function getGameSync(id: string) {
  return request<SyncState>(`/api/dev/games/${id}/sync/`);
}

export async function saveGameSync(id: string, offset_s: number, source: GameSync['source'] = 'manual') {
  return request<SyncState>(`/api/dev/games/${id}/sync/`, { method: 'PUT', body: JSON.stringify({ offset_s, source }) });
}

export async function getPlayerPairs() {
  return request<PlayerPair[]>('/api/dev/games/pairs/');
}

export async function createUploadGame(body: {
  connection_id: string;
  title?: string;
  court_mode?: 'singles' | 'doubles';
  ends: Partial<Record<GameEnd, string>>;
  start_at?: Partial<Record<GameEnd, string>>;
}) {
  return request<DevGame>('/api/dev/games/upload/', { method: 'POST', body: JSON.stringify(body) });
}

export type VideoKind = 'raw' | 'annotated';

export interface VideoPrepare {
  state: 'ready' | 'converting' | 'error';
  error?: string;
  kind: VideoKind;
  end: GameEnd;
  fps: number;
  frames: number;
  width: number;
  height: number;
  duration_s: number;
}

export interface PendingUpload {
  id: string;
  file_name: string;
  size: number;
  received: number;
  complete: boolean;
  created_at: string;
}

/** Uploads waiting on the server (finished, or part-sent and resumable), not yet in a game. */
export async function getPendingUploads() {
  return request<PendingUpload[]>('/api/dev/games/pending-uploads/');
}

export async function discardPendingUpload(id: string) {
  return request<void>(`/api/dev/games/pending-uploads/${id}/`, { method: 'DELETE' });
}

/** A finished upload becomes the missing end of an existing finished game. */
export async function attachUploadToGame(gameId: string, end: GameEnd, uploadId: string) {
  return request<DevGame>(`/api/dev/games/${gameId}/attach-upload/`, {
    method: 'POST',
    body: JSON.stringify({ end, upload_id: uploadId }),
  });
}

export async function getDevGames(status?: GameStatus) {
  return request<DevGame[]>(`/api/dev/games/${status ? `?status=${status}` : ''}`);
}

export async function getDevGame(id: string) {
  return request<DevGame>(`/api/dev/games/${id}/`);
}

export interface AnalysisProgress {
  started_at: string;
  elapsed_s: number;
  run_index: number;
  runs: { key: string; label: string; frames: number }[];
  run_label: string;
  run_frame: number;
  run_frames: number;
  frames_done: number;
  frames_total: number;
  fraction: number | null;
  fps: number | null;
  eta_s: number | null;
  cancelling: boolean;
}

export async function cancelDevGameAnalysis(id: string) {
  return request<{ cancelling: boolean; reset?: boolean; game: DevGame }>(`/api/dev/games/${id}/cancel-analysis/`, { method: 'POST' });
}

export async function analyzeDevGame(id: string, segmentIds?: string[]) {
  return request<DevGame>(`/api/dev/games/${id}/analyze/`, {
    method: 'POST',
    body: JSON.stringify(segmentIds ? { segment_ids: segmentIds } : {}),
  });
}

export async function saveDevGameSegments(id: string, segments: VideoSegment[]) {
  return request<DevGame>(`/api/dev/games/${id}/segments/`, {
    method: 'PUT',
    body: JSON.stringify({ segments }),
  });
}

/** Starts (or checks) the browser-playable conversion of a recording. Poll until state is ready. */
export async function prepareDevGameVideo(id: string, end: GameEnd, kind: VideoKind) {
  return request<VideoPrepare>(`/api/dev/games/${id}/video/${end}/prepare/`, {
    method: 'POST',
    body: JSON.stringify({ kind }),
  });
}

export function devGameVideoUrl(id: string, end: GameEnd, kind: VideoKind) {
  return `${API_URL}/api/dev/games/${id}/video/${end}/?kind=${kind}`;
}

/** ZIP for data analysis. No segment ids = every analysed run (full ends + segments). */
export function devGameExportUrl(id: string, segmentIds?: string[]) {
  const q = segmentIds && segmentIds.length ? `?segments=${segmentIds.map(encodeURIComponent).join(',')}` : '';
  return `${API_URL}/api/dev/games/${id}/export/${q}`;
}

/** Start a scheduled game for both players; the server refuses unless both phones are online. */
export async function startDevGame(id: string) {
  return request<DevGame>(`/api/dev/games/${id}/start/`, { method: 'POST' });
}

/** Developer recording control for a live game (one file per game). */
export async function recordDevGame(id: string, action: 'start' | 'pause' | 'resume') {
  return request<DevGame>(`/api/dev/games/${id}/record/`, { method: 'POST', body: JSON.stringify({ action }) });
}

/** End this live game and start a new one for the same players and cameras; returns the new game. */
export async function nextDevGame(id: string) {
  return request<DevGame>(`/api/dev/games/${id}/next/`, { method: 'POST' });
}

export async function stopDevGame(id: string) {
  return request<DevGame>(`/api/dev/games/${id}/stop/`, { method: 'POST' });
}

export function devGameChartUrl(id: string, end: GameEnd) {
  return `${API_URL}/api/dev/games/${id}/chart/${end}/`;
}

// Data prep: batch analysis and labelling-dataset exports across games.
/** One selectable clip: a whole end of a recording (segment_id null) or a trimmed segment. */
export interface ClipRef {
  game_id: string;
  end: GameEnd;
  segment_id: string | null;
}

export interface DatasetOptions {
  raw: boolean;
  overlay: boolean;
  /** Frames per second saved as JPGs for labelling; 0 = none. */
  frames_fps: number;
  /** YOLO pre-labels (ball, player, racket) for the saved frames, from the stock detector. */
  prelabels: boolean;
  analysis: boolean;
  jpeg_quality: number;
}

export interface DatasetExport {
  id: string;
  name: string;
  created_by: string | null;
  clips: ClipRef[];
  options: DatasetOptions;
  /** First export of this family (null for the first one); re-exports count up from version 1. */
  parent: string | null;
  version: number;
  status: 'queued' | 'running' | 'done' | 'failed';
  progress: string;
  error: string;
  result: {
    clips: number;
    failed_clips: number;
    frames: number;
    labelled_frames: number;
    size_bytes: number;
    skipped?: number;
  } | null;
  created_at: string;
  finished_at: string | null;
}

export async function getDatasetDefaults() {
  return request<{ options: DatasetOptions; classes: string[]; max_frames_per_clip: number }>('/api/dev/datasets/defaults/');
}

export async function getDatasetExports() {
  return request<DatasetExport[]>('/api/dev/datasets/');
}

export async function createDatasetExport(clips: ClipRef[], options: DatasetOptions, name?: string) {
  return request<DatasetExport>('/api/dev/datasets/', { method: 'POST', body: JSON.stringify({ clips, options, name }) });
}

export async function deleteDatasetExport(id: string) {
  return request<void>(`/api/dev/datasets/${id}/`, { method: 'DELETE' });
}

export function datasetDownloadUrl(id: string) {
  return `${API_URL}/api/dev/datasets/${id}/download/`;
}

// ------------------------------------------------------------------ post-analysis (re-run with new settings)
export interface ExportRun {
  run_id: string;
  label: string;
  game_id?: string | null;
  end?: string | null;
  segment_id?: string | null;
  has_tracks: boolean;
  has_keypoints: boolean;
}

export interface SettingSpec {
  default: number;
  min: number;
  max: number;
}

export interface AnalysisSettingsSchema {
  movement: Record<string, SettingSpec>;
  strokes: Record<string, SettingSpec>;
  handedness: { players: string[]; values: Array<'right' | 'left'> };
}

export interface AnalysisSettings {
  movement: Record<string, number>;
  strokes: Record<string, number>;
  handedness: Record<string, 'right' | 'left'>;
}

export interface ComparisonRow {
  player: string;
  group: 'movement' | 'strokes' | 'total';
  metric: string;
  default: number | null;
  new: number | null;
  delta: number | null;
  delta_pct: number | null;
}

export interface ReanalysisRun extends ExportRun {
  error?: string;
  comparison?: ComparisonRow[];
}

export interface DatasetAnalysisCounts {
  runs: number;
  failed: number;
  with_tracks: number;
  with_keypoints: number;
}

export interface DatasetAnalysis {
  id: string;
  export: string;
  export_name: string;
  name: string;
  created_by: string | null;
  run_ids: string[];
  settings: AnalysisSettings;
  status: 'queued' | 'running' | 'done' | 'failed';
  progress: string;
  error: string;
  created_at: string;
  finished_at: string | null;
  counts?: DatasetAnalysisCounts | null;
  result?: {
    changed: Partial<AnalysisSettings>;
    runs: ReanalysisRun[];
    totals: ComparisonRow[];
    counts: DatasetAnalysisCounts;
  } | null;
}

export async function getExportRuns(exportId: string) {
  return request<ExportRun[]>(`/api/dev/datasets/${exportId}/runs/`);
}

export async function getAnalysisSettingsSchema() {
  return request<AnalysisSettingsSchema>('/api/dev/dataset-analyses/defaults/');
}

export async function getDatasetAnalyses(exportId: string) {
  return request<DatasetAnalysis[]>(`/api/dev/dataset-analyses/?export=${encodeURIComponent(exportId)}`);
}

export async function getDatasetAnalysis(id: string) {
  return request<DatasetAnalysis>(`/api/dev/dataset-analyses/${id}/`);
}

export async function createDatasetAnalysis(exportId: string, runIds: string[], settings: AnalysisSettings, name?: string) {
  return request<DatasetAnalysis>('/api/dev/dataset-analyses/', {
    method: 'POST',
    body: JSON.stringify({ export_id: exportId, run_ids: runIds, settings, name }),
  });
}

export async function deleteDatasetAnalysis(id: string) {
  return request<void>(`/api/dev/dataset-analyses/${id}/`, { method: 'DELETE' });
}

export function datasetAnalysisDownloadUrl(id: string) {
  return `${API_URL}/api/dev/dataset-analyses/${id}/download/`;
}

// ------------------------------------------------------------------ export checklist
export type StepState = 'done' | 'partial' | 'running' | 'missing';
export type ChecklistStepName = 'analysed' | 'calibrated' | 'boxes' | 'strokes';

export interface ChecklistStep {
  state: StepState;
  detail: string;
  job_id?: string | null;
  camera_id?: string | null;
  done_frames?: number;
  frames?: number;
  count?: number;
}

export interface ChecklistClip {
  ref: ClipRef;
  end_label: string;
  clip_id: string | null;
  label: string;
  available: boolean;
  game_id?: string;
  /** The recording was uploaded: calibrate on a frame, not a live camera. */
  uploaded?: boolean;
  steps: Record<ChecklistStepName, ChecklistStep>;
  exported: {
    analysis: boolean;
    pose: boolean;
    labels: boolean;
    gt_done_frames: number;
    gt_strokes: number;
    gt_strokes_done: boolean;
  } | null;
  stale: ChecklistStepName[];
}

export interface ExportChecklist {
  export: { id: string; name: string; version: number; status: string; parent_id: string | null; finished_at: string | null };
  versions: { id: string; name: string; version: number; status: string; created_at: string; finished_at: string | null }[];
  clips: ChecklistClip[];
  counts: Record<ChecklistStepName, Record<StepState, number>>;
  needs_reexport: boolean;
}

/** One recorded clip (a full end or a trimmed segment) with its stages, for the Data prep table. */
export interface LibraryClip {
  key: string;
  ref: ClipRef;
  game_id: string;
  game_title: string;
  players: (string | null)[];
  started_at: string | null;
  court_mode: 'singles' | 'doubles';
  dev_mode: boolean;
  label: string;
  end_label: string;
  kind: 'full' | 'segment';
  source: 'live' | 'upload';
  uploaded: boolean;
  /** Seconds; null when a full recording's length is unknown. */
  duration_s: number | null;
  start_s: number;
  end_s: number | null;
  segments_on_end: number;
  overlay: 'analysis' | 'live' | null;
  steps: Record<ChecklistStepName, ChecklistStep & { failed?: boolean }>;
  ready: boolean;
}

export interface LibraryStages {
  clips: LibraryClip[];
  counts: Record<ChecklistStepName, Record<StepState, number>>;
  ready: number;
}

export async function getLibraryStages() {
  return request<LibraryStages>('/api/dev/datasets/stages/');
}

export async function getExportChecklist(exportId: string) {
  return request<ExportChecklist>(`/api/dev/datasets/${exportId}/checklist/`);
}

export async function reexportDataset(exportId: string) {
  return request<DatasetExport & { dropped_clips: number }>(`/api/dev/datasets/${exportId}/reexport/`, { method: 'POST' });
}

/** Analyse the selected clips: one background run per game. */
export async function analyzeClips(clips: ClipRef[]) {
  return request<{ started: string[]; errors: Record<string, string> }>('/api/dev/datasets/analyze/', {
    method: 'POST',
    body: JSON.stringify({ clips }),
  });
}

export async function startCalibrationPreview(gameId: string) {
  return request<DevGame>(`/api/dev/games/${gameId}/preview/`, { method: 'POST' });
}

export async function stopCalibrationPreview(gameId: string) {
  return request<DevGame>(`/api/dev/games/${gameId}/preview/`, { method: 'DELETE' });
}

// Calibration: pixel positions of known court points in one camera's frame.
export type AnchorsPx = Record<string, [number, number]>;

export interface CalibrationInfo {
  method: string;
  anchors_px: AnchorsPx;
  reproj_error_px: number;
  reproj_error_cm: number;
  /** Mean error refitting without each point in turn (5+ points), else null. Honest, unlike reproj_error_cm. */
  loo_error_cm?: number | null;
}

export async function getCalibration(cameraId: string) {
  return request<{ calibration: CalibrationInfo | null }>(`/api/field/cameras/${cameraId}/calibration/`);
}

export async function saveCalibration(cameraId: string, anchors_px: AnchorsPx, method = 'manual') {
  return request<{ ok: boolean; method: string; anchors_px: AnchorsPx; reproj_error_cm: number; loo_error_cm?: number | null }>(
    `/api/field/cameras/${cameraId}/calibration/`,
    { method: 'POST', body: JSON.stringify({ anchors_px, method }) }
  );
}

export async function autoCalibrate(cameraId: string) {
  return request<{ ok: boolean; confidence: number; note: string; anchors_px: AnchorsPx; reproj_error_cm: number | null }>(
    `/api/field/cameras/${cameraId}/calibration/auto/`,
    { method: 'POST' }
  );
}

/** JPEG of the camera's latest frame. raw = without overlays (for clicking points). */
export function cameraSnapshotUrl(cameraId: string, raw: boolean) {
  return `${API_URL}/api/field/cameras/${cameraId}/snapshot.jpg/?raw=${raw}&t=${Date.now()}`;
}

// Streaming: how phones encode frames (Dev tools > Streaming)
export interface StreamSettings {
  width: number;
  quality: number;
  fps: number;
  adaptive: boolean;
  min_width: number;
  min_quality: number;
  min_fps: number;
  yolo_imgsz: number;
  updated_at?: string;
  updated_by?: string | null;
}

export interface LiveStreamStat {
  camera_id: string;
  game_id?: string;
  game_status?: GameStatus;
  pair?: string;
  end?: GameEnd;
  player?: string | null;
  kbps?: number;
  fps?: number;
  avg_kb?: number | null;
  width?: number | null;
  height?: number | null;
  quality?: number | null;
  target_fps?: number | null;
  throttled?: boolean;
}

export async function getStreamSettings() {
  return request<StreamSettings>('/api/dev/stream-settings/');
}

export async function saveStreamSettings(data: Partial<StreamSettings>) {
  return request<StreamSettings>('/api/dev/stream-settings/', { method: 'PUT', body: JSON.stringify(data) });
}

export async function getLiveStreams() {
  return request<{ cameras: LiveStreamStat[] }>('/api/dev/stream-settings/live/');
}

// Annotation: ground-truth player boxes (MOT) and court homography points on clip frames.
export type Bbox = [number, number, number, number];

export interface AnnotationBox {
  id: number;
  bbox: Bbox;
}

export interface AnnotationFrameLabel {
  boxes: AnnotationBox[];
  done: boolean;
  by?: string;
}

export interface ErrorSummary {
  mean_cm: number;
  max_cm: number;
  n: number;
}

export interface AnnotationCalibration {
  ok?: boolean;
  message?: string;
  anchors_px?: Record<string, [number, number]>;
  checks_px?: Record<string, [number, number]>;
  H_img_to_court?: number[][];
  H_court_to_img?: number[][];
  num_anchors?: number;
  residual_cm?: Record<string, number>;
  residual_summary?: ErrorSummary | null;
  leave_one_out_cm?: Record<string, number>;
  leave_one_out_summary?: ErrorSummary | null;
  check_cm?: Record<string, number>;
  check_summary?: ErrorSummary | null;
  seeded_from?: string;
  /** Cameras this fit was sent to (Use for camera). */
  applied?: { game_id: string; end: GameEnd; camera_id: string; scale: number; size_from: string; by: string; at: string }[];
}

export interface AnnotationProbe {
  frame: number;
  u: number;
  v: number;
  x_m: number;
  y_m: number;
  label?: string;
}

export interface AnnotationOptions {
  step: number;
  max_frames: number;
  prelabel: boolean;
}

export interface AnnotationJobSummary {
  id: string;
  name: string;
  created_by: string | null;
  source: {
    kind: 'clip' | 'upload';
    label?: string;
    file_name?: string;
    export_id?: string;
    export_name?: string;
    game_id?: string;
    end?: GameEnd;
    segment_id?: string | null;
  };
  status: 'queued' | 'running' | 'ready' | 'failed';
  progress: string;
  error: string;
  fps: number;
  width: number;
  height: number;
  start_frame: number;
  end_frame: number | null;
  step: number;
  prelabel: boolean;
  frame_count: number;
  done_count: number;
  box_count: number;
  calibration_summary: {
    fit_points: number;
    leave_one_out: ErrorSummary | null;
    check: ErrorSummary | null;
  } | null;
  created_at: string;
  updated_at: string;
}

export interface AnnotationJob extends AnnotationJobSummary {
  frames: number[];
  prelabels: Record<string, { bbox: Bbox; conf: number }[]>;
  labels: Record<string, AnnotationFrameLabel>;
  calibration: AnnotationCalibration;
  probes: AnnotationProbe[];
  strokes: AnnotationStrokes;
  court: {
    points: Record<string, [number, number]>;
    lines: [string, [number, number], [number, number]][];
  };
}

export async function getAnnotationJobs() {
  return request<AnnotationJobSummary[]>('/api/dev/annotations/');
}

export async function getAnnotationJob(id: string) {
  return request<AnnotationJob>(`/api/dev/annotations/${id}/`);
}

/** One job per clip, from a dataset export or from picked clips. */
export type StrokeType = 'forehand' | 'backhand' | 'overhead';

export interface StrokeLabel {
  frame: number;
  player: 1 | 2;
  type: StrokeType;
}

export interface AnnotationStrokes {
  items?: StrokeLabel[];
  done?: boolean;
  by?: string;
}

export async function saveAnnotationStrokes(id: string, items: StrokeLabel[], done: boolean) {
  return request<AnnotationStrokes>(`/api/dev/annotations/${id}/strokes/`, {
    method: 'PUT',
    body: JSON.stringify({ items, done }),
  });
}

export async function createAnnotationJobs(
  source: { export_id: string; clips?: ClipRef[] } | { clips: ClipRef[] },
  options: AnnotationOptions,
) {
  return request<AnnotationJobSummary[]>('/api/dev/annotations/', {
    method: 'POST',
    body: JSON.stringify({ ...source, options }),
  });
}

export async function deleteAnnotationJob(id: string) {
  return request<void>(`/api/dev/annotations/${id}/`, { method: 'DELETE' });
}

export async function retryAnnotationJob(id: string) {
  return request<void>(`/api/dev/annotations/${id}/retry/`, { method: 'POST' });
}

export async function saveAnnotationLabels(id: string, frames: Record<string, AnnotationFrameLabel>) {
  return request<{ done: number; frames: number }>(`/api/dev/annotations/${id}/labels/`, {
    method: 'POST',
    body: JSON.stringify({ frames }),
  });
}

export async function saveAnnotationCalibration(
  id: string,
  anchors_px: Record<string, [number, number]>,
  checks_px: Record<string, [number, number]>,
  frame: number
) {
  return request<AnnotationCalibration>(`/api/dev/annotations/${id}/calibration/`, {
    method: 'POST',
    body: JSON.stringify({ anchors_px, checks_px, frame }),
  });
}

export async function saveAnnotationProbes(id: string, probes: AnnotationProbe[]) {
  return request<AnnotationProbe[]>(`/api/dev/annotations/${id}/probes/`, { method: 'PUT', body: JSON.stringify(probes) });
}

export function annotationFrameUrl(id: string, frame: number) {
  return `${API_URL}/api/dev/annotations/${id}/frames/${frame}/`;
}

export function annotationExportUrl(id: string, withFrames = false) {
  return `${API_URL}/api/dev/annotations/${id}/export/${withFrames ? '?frames=1' : ''}`;
}

/**
 * Upload a video in chunks (the proxy and Cloudflare cap one request at 100 MB), then
 * queue a job for it. A chunk the server rejects with 409 is resumed from its offset.
 */
export async function uploadAnnotationVideo(
  file: File,
  job: { name?: string; start_s?: number; end_s?: number | null; options: AnnotationOptions },
  onProgress?: (fraction: number) => void
) {
  const uploadId = await uploadVideoFile(file, onProgress);
  return request<AnnotationJobSummary>(`/api/dev/annotations/uploads/${uploadId}/finish/`, {
    method: 'POST',
    body: JSON.stringify(job),
  });
}

/**
 * Send a video in chunks and return its upload id. The upload then becomes an annotation job
 * (``uploadAnnotationVideo``) or part of a game (``createUploadGame``).
 */
export async function uploadVideoFile(file: File, onProgress?: (fraction: number) => void) {
  // The server resumes a part-sent upload of the same file name and size, and says how much it has.
  const init = await request<{ upload_id: string; chunk_bytes: number; received?: number }>('/api/dev/annotations/uploads/', {
    method: 'POST',
    body: JSON.stringify({ file_name: file.name, size: file.size }),
  });
  const url = `${API_URL}/api/dev/annotations/uploads/${init.upload_id}/`;
  let offset = init.received ?? 0;
  if (offset) onProgress?.(offset / file.size);
  let retries = 0;
  while (offset < file.size) {
    const chunk = file.slice(offset, offset + init.chunk_bytes);
    const res = await fetch(`${url}?offset=${offset}`, {
      method: 'PUT',
      credentials: 'include',
      headers: { 'Content-Type': 'application/octet-stream', 'X-CSRFToken': await ensureCsrfToken() },
      body: chunk,
    }).catch(() => null);
    if (res && res.ok) {
      offset = (await res.json()).received;
      retries = 0;
      onProgress?.(offset / file.size);
      continue;
    }
    const body = res ? await res.json().catch(() => ({})) : {};
    const resume = res?.status === 409 ? /Expected offset (\d+)/.exec(body.error || '') : null;
    if (resume) offset = Number(resume[1]);
    else if (++retries > 3) throw new Error(body.error || 'Upload failed. Check your connection and try again.');
  }
  return init.upload_id;
}

// Replay and per-person stats. 'app' = the two players' API, 'dev' = developers.
export type ReplayScope = 'app' | 'dev';
const gameBase = (scope: ReplayScope, id: string) => `/api/${scope === 'dev' ? 'dev/games' : 'games'}/${id}`;

export interface ReplayRun {
  key: string;
  label: string;
  end: GameEnd;
  fps: number;
  start_frame: number;
  end_frame: number | null;
  coverage_pct: number | null;
  calibrated: boolean;
  assigned: boolean;
}

/** From ``from_frame`` on, which person is in tracker slot 1 (near half) and slot 2 (far half). */
export interface PlayerSpan {
  from_frame: number;
  p1: string;
  p2: string;
}

export interface PlayerMap {
  runs?: Record<string, { spans: PlayerSpan[]; updated_by?: string; updated_at?: string }>;
  stats_end?: GameEnd;
}

export interface PersonStats {
  name: string;
  tracked_s: number;
  movement: {
    duration_s: number;
    smoothed_distance_m: number;
    peak_speed_kmh: number;
    avg_moving_speed_kmh: number;
    moving_s: number;
    rest_s: number;
    work_rest_ratio: number | null;
    lateral_pct: number;
    sprint_count: number;
    longest_sprint_s: number;
    fatigue_slope_kmh_per_min: number | null;
    heatmap: { cell_m: number; x_edges_m: number[]; y_edges_m: number[]; pct: number[][] } | null;
  };
  shots: {
    landed: number;
    in: number;
    out: number;
    close_calls: number;
    in_pct: number | null;
    avg_speed_kmh: number | null;
    max_speed_kmh: number | null;
  };
  strokes: { forehand: number; backhand: number; overhead: number; two_handed_backhand: number; total: number };
  points: { won: number; played: number };
  /** Serves judged against the service box (experimental). Missing on stats computed before serves existed. */
  serve?: {
    judged: number;
    first: number;
    first_in: number;
    first_in_pct: number | null;
    second: number;
    second_in: number;
    second_in_pct: number | null;
    double_faults: number;
    uncertain: number;
    deuce: number;
    ad: number;
    avg_between_points_s: number | null;
    over_shot_clock: number;
    fastest_in_kmh: number | null;
  };
}

export interface GameStats {
  end: GameEnd;
  end_label: string;
  runs: string[];
  run_labels: string[];
  computed_at: string;
  players: Record<string, PersonStats>;
}

export interface ReplayIndex {
  runs: ReplayRun[];
  players: { id: string; name: string }[];
  player_map: PlayerMap;
  stats: GameStats | null;
}

export interface ReplayData {
  run: ReplayRun;
  fps: number;
  court_mode: 'singles' | 'doubles';
  ball_states: Record<string, string>;
  /** Columnar, one entry per analysed frame; null = not seen. Positions are court metres. */
  tracks: {
    frame: number[];
    bx: (number | null)[];
    by: (number | null)[];
    bs: number[];
    bv: (number | null)[];
    p1x: (number | null)[];
    p1y: (number | null)[];
    p2x: (number | null)[];
    p2y: (number | null)[];
  };
  bounces: {
    frame: number;
    x: number | null;
    y: number | null;
    call: 'IN' | 'OUT';
    margin_cm: number | null;
    doubt: boolean;
    speed_kmh: number | null;
    half: 'near' | 'far' | null;
    line: string | null;
  }[];
  strokes: { frame: number; slot: 1 | 2; stroke: string; two_handed: boolean; x: number | null; y: number | null; confidence: number | null }[];
  points: { frame: number; winner_slot: 1 | 2; reason: string; score: string }[];
  serves?: ReplayServe[];
}

export interface ReplayServe {
  frame: number;
  slot: 1 | 2;
  number: 1 | 2;
  side: 'deuce' | 'ad';
  status: 'in' | 'fault' | 'let' | 'uncertain';
  reason: string;
  /** service_far_left | service_far_right | service_near_left | service_near_right */
  box: string;
  bounce_frame: number | null;
  bx: number | null;
  by: number | null;
  margin_cm: number | null;
  speed_kmh: number | null;
  double_fault: boolean;
  since_point_end_s: number | null;
  since_first_serve_s: number | null;
  over_clock: boolean;
}

export async function getReplayIndex(scope: ReplayScope, id: string) {
  return request<ReplayIndex>(`${gameBase(scope, id)}/replay/`);
}

export async function getReplayData(scope: ReplayScope, id: string, key: string) {
  return request<ReplayData>(`${gameBase(scope, id)}/replay/${key}/`);
}

export async function saveReplayPlayers(scope: ReplayScope, id: string, key: string, spans: PlayerSpan[], statsEnd?: GameEnd) {
  return request<{ player_map: PlayerMap; stats: GameStats | null }>(`${gameBase(scope, id)}/replay/${key}/players/`, {
    method: 'POST',
    body: JSON.stringify({ spans, stats_end: statsEnd }),
  });
}

export async function clearReplayPlayers(scope: ReplayScope, id: string, key: string) {
  return request<{ player_map: PlayerMap; stats: GameStats | null }>(`${gameBase(scope, id)}/replay/${key}/players/`, {
    method: 'DELETE',
  });
}

export async function prepareGameVideo(scope: ReplayScope, id: string, end: GameEnd, kind: VideoKind) {
  return request<VideoPrepare>(`${gameBase(scope, id)}/video/${end}/prepare/`, { method: 'POST', body: JSON.stringify({ kind }) });
}

export function gameVideoUrl(scope: ReplayScope, id: string, end: GameEnd, kind: VideoKind) {
  return `${API_URL}${gameBase(scope, id)}/video/${end}/?kind=${kind}`;
}

export interface MyStats {
  totals: {
    games: number;
    distance_m: number;
    sprints: number;
    in: number;
    out: number;
    in_pct: number | null;
    won: number;
    played: number;
    strokes: number;
    peak_speed_kmh: number;
    max_shot_kmh: number;
    tracked_s: number;
  };
  games: {
    game_id: string;
    title: string;
    opponent: string | null;
    scheduled_at: string;
    end_label: string;
    distance_m: number;
    peak_speed_kmh: number;
    sprints: number;
    in: number;
    out: number;
    in_pct: number | null;
    max_shot_kmh: number | null;
    won: number;
    played: number;
    strokes: number;
  }[];
}

export async function getMyStats() {
  return request<MyStats>('/api/games/my-stats/');
}

// No-login download links for finished dataset exports (e.g. wget on a training machine).
export interface ExportShareLink {
  id: string;
  label: string;
  /** Site-relative; prefix with window.location.origin for a full URL. */
  path: string;
  created_by: string | null;
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
  active: boolean;
  download_count: number;
  last_used_at: string | null;
}

export async function getExportLinks(exportId: string) {
  return request<ExportShareLink[]>(`/api/dev/datasets/${exportId}/links/`);
}

export async function createExportLink(exportId: string, expiresDays: number, label?: string) {
  return request<ExportShareLink>(`/api/dev/datasets/${exportId}/links/`, {
    method: 'POST',
    body: JSON.stringify({ expires_days: expiresDays, label }),
  });
}

export async function revokeExportLink(exportId: string, linkId: string) {
  return request<ExportShareLink>(`/api/dev/datasets/${exportId}/links/${linkId}/`, { method: 'DELETE' });
}

/** Use an annotation job's homography as a game end's camera calibration (live feed + next analysis). */
export async function applyAnnotationCalibration(id: string, target: { game_id?: string; end?: GameEnd; reanalyse?: boolean }) {
  return request<{
    applied: { game_id: string; end: GameEnd; camera_id: string; scale: number; size_from: string };
    camera_reproj_error_cm: number;
    camera_loo_error_cm: number | null;
    reanalysing: boolean;
    reanalyse_error?: string;
  }>(`/api/dev/annotations/${id}/apply-calibration/`, { method: 'POST', body: JSON.stringify(target) });
}

// ------------------------------------------------------------------ improvement cycles
export interface Cycle {
  id: string;
  fingerprint: string;
  commits: string[];
  first_seen: string;
  last_seen: string;
  label: string;
  notes: string;
  runs: number;
}

export interface CycleRun {
  source: { game_id: string; game_title?: string; run_id: string; end?: GameEnd; camera_id?: string; label?: string };
  recorded_at: string;
  stages: Record<string, unknown>;
}

export interface CycleReport {
  metrics: string[];
  columns: { cycle: Cycle; runs: number; values: Record<string, number | null> }[];
}

export async function getCycles() {
  return request<{ current: { commit: string | null; fingerprint: string }; cycles: Cycle[] }>('/api/dev/cycles/');
}

export async function getCycle(id: string) {
  return request<{ cycle: Cycle; runs: CycleRun[] }>(`/api/dev/cycles/${id}/`);
}

export async function updateCycle(id: string, body: { label?: string; notes?: string }) {
  return request<Cycle>(`/api/dev/cycles/${id}/`, { method: 'PATCH', body: JSON.stringify(body) });
}

function cycleQuery(cycles: string[], games?: string[]) {
  const q = new URLSearchParams();
  if (cycles.length) q.set('cycles', cycles.join(','));
  if (games?.length) q.set('games', games.join(','));
  return q;
}

export async function getCycleReport(cycles: string[], games?: string[]) {
  return request<CycleReport>(`/api/dev/cycles/report/?${cycleQuery(cycles, games)}`);
}

/** Download link (same-origin, uses the session cookie) for the report as Markdown or CSV. */
export function cycleReportUrl(cycles: string[], output: 'md' | 'csv', games?: string[]) {
  const q = cycleQuery(cycles, games);
  q.set('output', output);
  return `/api/dev/cycles/report/?${q}`;
}

// Training-volume sweep (dev): data batches, experiments, results, comments, exports
export interface SweepOption {
  value: string;
  label: string;
}
export interface SweepMetric {
  key: string;
  group: 'ball' | 'player' | 'bounce' | 'cost';
  label: string;
  unit?: string;
  max?: number;
  target?: number;
  dir?: 'min' | 'max';
}
export interface SweepGroup {
  group: SweepMetric['group'];
  title: string;
  lead: string;
  charts: string[];
}
export interface SweepMeta {
  sources: SweepOption[];
  captures: SweepOption[];
  holders: SweepOption[];
  splits: SweepOption[];
  eval_splits: string[];
  fractions: number[];
  metrics: SweepMetric[];
  groups: SweepGroup[];
  note_keys: string[];
}
export interface SweepBatch {
  id: string;
  name: string;
  source: string;
  capture: string;
  holder: string;
  split: string;
  labels: string[];
  sessions: number | null;
  ball_frames: number | null;
  player_frames: number | null;
  bounces: number | null;
  notes: string;
  clip_ref: { game_id: string; end: string; segment_id: string | null } | null;
  imported: boolean;
  labelled: string[];
  annotation_job_id: string;
  annotation: { job_id: string; name: string; status: string; done: number; total: number } | null;
  set_status: '' | 'downloading' | 'processing' | 'ready' | 'failed';
  set_error: string;
  created_at: string;
  updated_at: string;
}
export interface SweepLeak {
  game_id: string;
  splits: string[];
  batches: string[];
}
export interface SweepFilter {
  source: string[];
  capture: string[];
  holder: string[];
  labels: string[];
}
export interface SweepPool {
  batches: number;
  sessions: number;
  ball: number;
  player: number;
  bounces: number;
}
export type SweepValues = Record<string, number>;
export interface SweepRun {
  fraction: number;
  frames: { ball: number; player: number; bounces: number };
  metrics: Record<string, SweepValues>;
  updated_at: string;
}
export interface SweepExperiment {
  id: string;
  name: string;
  model: string;
  filter: SweepFilter;
  pool: SweepPool;
  pool_now: SweepPool | null;
  pool_batch_ids: string[];
  base_model: { id: string; name: string; metrics: Record<string, SweepValues> } | null;
  runs: SweepRun[];
  created_at: string;
}

export function getSweepMeta() {
  return request<SweepMeta>('/api/dev/sweep/meta/');
}
export function getSweepBatches() {
  return request<{ batches: SweepBatch[]; leaks: SweepLeak[] }>('/api/dev/sweep/batches/');
}
export function createSweepBatch(body: Partial<SweepBatch>) {
  return request<SweepBatch>('/api/dev/sweep/batches/', { method: 'POST', body: JSON.stringify(body) });
}
export function updateSweepBatch(id: string, body: Partial<SweepBatch>) {
  return request<SweepBatch>(`/api/dev/sweep/batches/${id}/`, { method: 'PATCH', body: JSON.stringify(body) });
}
export function deleteSweepBatch(id: string) {
  return request<void>(`/api/dev/sweep/batches/${id}/`, { method: 'DELETE' });
}
export function importSweepClips() {
  return request<{ created: number; updated: number; clips: number; jobs: number; warning: string }>('/api/dev/sweep/batches/import/', {
    method: 'POST',
  });
}
export function labelSweepBatches(ids: string[], label: string, remove = false) {
  return request<{ changed: number }>('/api/dev/sweep/batches/label/', {
    method: 'POST',
    body: JSON.stringify({ ids, label, remove }),
  });
}
export function getSweepExperiments() {
  return request<SweepExperiment[]>('/api/dev/sweep/experiments/');
}
export function createSweepExperiment(body: { name: string; model: string; filter: SweepFilter; base_model?: string | null }) {
  return request<SweepExperiment>('/api/dev/sweep/experiments/', { method: 'POST', body: JSON.stringify(body) });
}
export function deleteSweepExperiment(id: string) {
  return request<void>(`/api/dev/sweep/experiments/${id}/`, { method: 'DELETE' });
}
export function setSweepResults(id: string, fraction: number, split: string, metrics: Record<string, unknown>) {
  return request<{ saved: string[]; ignored: string[]; run: SweepRun }>(`/api/dev/sweep/experiments/${id}/results/`, {
    method: 'POST',
    body: JSON.stringify({ fraction, split, metrics }),
  });
}
export function getSweepNotes() {
  return request<Record<string, string>>('/api/dev/sweep/notes/');
}
export function saveSweepNote(key: string, text: string) {
  return request<{ key: string; text: string }>(`/api/dev/sweep/notes/${key}/`, {
    method: 'PUT',
    body: JSON.stringify({ text }),
  });
}
export interface SweepModel {
  id: string;
  name: string;
  kind: 'pretrained' | 'finetuned';
  weights: string;
  weights_found: boolean;
  imgsz: number;
  notes: string;
  active: boolean;
  base: { id: string; name: string } | null;
  experiment: { id: string; name: string } | null;
  fraction: number | null;
  metrics: Record<string, SweepValues>;
  metrics_source: 'run' | 'own';
  created_at: string;
}
export interface SweepBenchRow {
  model_id: string;
  model: string;
  base_id: string;
  base: string;
  split: string;
  metric: string;
  pretrained: number | null;
  finetuned: number | null;
  delta: number | null;
  pretrained_pass: boolean | null;
  finetuned_pass: boolean | null;
}
export interface SweepModelBody {
  name?: string;
  kind?: 'pretrained' | 'finetuned';
  weights?: string;
  imgsz?: number;
  base?: string | null;
  experiment?: string | null;
  fraction?: number | null;
  notes?: string;
}
export function getSweepModels() {
  return request<{ models: SweepModel[]; benchmark: SweepBenchRow[] }>('/api/dev/sweep/models/');
}
export function createSweepModel(body: SweepModelBody) {
  return request<SweepModel>('/api/dev/sweep/models/', { method: 'POST', body: JSON.stringify(body) });
}
export function deleteSweepModel(id: string) {
  return request<void>(`/api/dev/sweep/models/${id}/`, { method: 'DELETE' });
}
export function activateSweepModel(id: string) {
  return request<SweepModel>(`/api/dev/sweep/models/${id}/activate/`, { method: 'POST' });
}
export function deactivateSweepModels() {
  return request<{ active: null }>('/api/dev/sweep/models/deactivate/', { method: 'POST' });
}
export function setSweepModelResults(id: string, split: string, metrics: Record<string, unknown>) {
  return request<{ saved: string[]; ignored: string[]; model: SweepModel }>(`/api/dev/sweep/models/${id}/results/`, {
    method: 'POST',
    body: JSON.stringify({ split, metrics }),
  });
}
export function sweepExportUrl(kind: 'notebook' | 'results' | 'batches' | 'models') {
  return `${API_URL}/api/dev/sweep/export/${kind}/`;
}

// Training tab
export type TrainTarget = 'player' | 'ball' | 'both';
export interface TrainParams {
  target: TrainTarget;
  fractions: number[];
  epochs_frozen: number;
  epochs_full: number;
  freeze: number;
  imgsz: number | null;
  batch: number;
  patience: number;
  seed: number;
  f1_px: number;
  rescore_base: boolean;
}
export interface TrainEpoch {
  epoch: number;
  phase: 's1' | 's2';
  box_loss: number | null;
  cls_loss: number | null;
  map50: number | null;
  precision: number | null;
  recall: number | null;
}
export interface TrainJob {
  id: string;
  experiment: { id: string; name: string; base_model: string | null };
  params: TrainParams;
  status: 'queued' | 'running' | 'paused' | 'stopped' | 'done' | 'failed';
  message: string;
  error: string;
  current: { step?: string; fraction?: number; phase?: string; epoch?: number; epochs?: number };
  steps_done: number;
  steps_total: number;
  counts: (Record<string, number> & { skipped_batches?: string[] }) | null;
  stop_requested: boolean;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  history?: Record<string, TrainEpoch[]>;
  steps?: string[];
  log?: string[];
}
export function getTrainingJobs() {
  return request<{ jobs: TrainJob[]; gpu_busy: string }>('/api/dev/sweep/training/');
}
export function getTrainingJob(id: string) {
  return request<TrainJob>(`/api/dev/sweep/training/${id}/`);
}
export function startTraining(experiment: string, params: Partial<TrainParams>) {
  return request<TrainJob>('/api/dev/sweep/training/', { method: 'POST', body: JSON.stringify({ experiment, params }) });
}
export function stopTraining(id: string) {
  return request<TrainJob>(`/api/dev/sweep/training/${id}/stop/`, { method: 'POST' });
}
export function resumeTraining(id: string) {
  return request<TrainJob>(`/api/dev/sweep/training/${id}/resume/`, { method: 'POST' });
}
export function deleteTraining(id: string) {
  return request<void>(`/api/dev/sweep/training/${id}/`, { method: 'DELETE' });
}
export function importSweepSetUrl(body: { url: string; name?: string; source: string; split: string }) {
  return request<SweepBatch>('/api/dev/sweep/sets/', { method: 'POST', body: JSON.stringify(body) });
}
/** Multipart upload with progress (fetch has no upload progress). */
export async function uploadSweepSet(form: FormData, onProgress: (pct: number) => void): Promise<SweepBatch> {
  const csrf = await ensureCsrfToken();
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('POST', `${API_URL}/api/dev/sweep/sets/`);
    xhr.withCredentials = true;
    xhr.setRequestHeader('X-CSRFToken', csrf);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onload = () => {
      let data: { error?: string; detail?: string } & Partial<SweepBatch> = {};
      try {
        data = JSON.parse(xhr.responseText);
      } catch {
        /* not JSON, e.g. a proxy size error */
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(data as SweepBatch);
      else if (xhr.status === 413) reject(new Error('The file is too large for upload. Use a download URL instead.'));
      else reject(new Error(data.error || data.detail || `Upload failed (${xhr.status})`));
    };
    xhr.onerror = () => reject(new Error('Upload failed: the connection dropped.'));
    xhr.send(form);
  });
}

// Public report links for the sweep (no login; e.g. for an LLM to write a report)
export interface SweepShareLink {
  id: string;
  label: string;
  include_names: boolean;
  path: string;
  created_by: string | null;
  created_at: string;
  expires_at: string;
  revoked_at: string | null;
  active: boolean;
  use_count: number;
  last_used_at: string | null;
}
export function getSweepShareLinks() {
  return request<SweepShareLink[]>('/api/dev/sweep/share/');
}
export function createSweepShareLink(body: { expires_days: number; label: string; include_names: boolean }) {
  return request<SweepShareLink>('/api/dev/sweep/share/', { method: 'POST', body: JSON.stringify(body) });
}
export function revokeSweepShareLink(id: string) {
  return request<SweepShareLink>(`/api/dev/sweep/share/${id}/`, { method: 'DELETE' });
}
