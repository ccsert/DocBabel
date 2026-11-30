import api from '../api';

export function formatDuration(seconds: number | null): string {
  if (!seconds || seconds <= 0) return '秒完成/未记录';
  if (seconds < 60) return `${Math.round(seconds)} 秒`;
  const minutes = Math.floor(seconds / 60);
  const remain = Math.round(seconds % 60);
  if (minutes < 60) return `${minutes} 分 ${remain} 秒`;
  const hours = Math.floor(minutes / 60);
  return `${hours} 小时 ${minutes % 60} 分`;
}

export async function getBlobErrorDetail(err: unknown, fallback: string): Promise<string> {
  const apiError = err as { response?: { data?: Blob | { detail?: string | { message?: string } } } };
  const data = apiError.response?.data;
  if (data instanceof Blob) {
    try {
      const payload = JSON.parse(await data.text()) as { detail?: string | { message?: string } };
      if (typeof payload.detail === 'string') return payload.detail;
      if (payload.detail?.message) return payload.detail.message;
    } catch {
      return fallback;
    }
    return fallback;
  }
  if (data && typeof data === 'object' && 'detail' in data) {
    if (typeof data.detail === 'string') return data.detail;
    if (data.detail && typeof data.detail === 'object' && data.detail.message) {
      return data.detail.message;
    }
  }
  return fallback;
}

export async function downloadTaskFile(
  taskId: number,
  fileType: 'mono' | 'dual',
  originalFilename: string,
): Promise<void> {
  const response = await api.get(`/tasks/${taskId}/download/${fileType}`, {
    responseType: 'blob',
  });
  const blob = new Blob([response.data], { type: 'application/pdf' });
  const objectUrl = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = objectUrl;
  const stem = originalFilename.replace(/\.[^.]+$/, '') || 'document';
  link.download = `${stem}_${fileType === 'mono' ? '译文' : '双语'}.pdf`;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
}

export async function previewTaskFile(
  taskId: number,
  fileType: 'mono' | 'dual',
): Promise<void> {
  const response = await api.get(`/tasks/${taskId}/download/${fileType}`, {
    responseType: 'blob',
  });
  const blob = new Blob([response.data], { type: 'application/pdf' });
  const objectUrl = URL.createObjectURL(blob);
  window.open(objectUrl, '_blank', 'noopener,noreferrer');
  window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000);
}
