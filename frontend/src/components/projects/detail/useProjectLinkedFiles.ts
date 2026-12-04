import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api } from '../../../api/client';
import type { LibraryFileListItem } from '../../../api/client';
import { projectKeys } from '../projectQueries';
import { hasActivePrints, toFileCounts, type FileCounts } from '../../../utils/projectFileProgress';

/** The project's linked File Manager folders, their files and the per-file
 *  completed-run counts (#1897). The page reads them for the complete-sets
 *  target and the details rail, and hands them to the linked-folders panel. */
export function useProjectLinkedFiles(projectId: number) {
  const { data: linkedFolders } = useQuery({
    queryKey: projectKeys.linkedFolders(projectId),
    queryFn: () => api.getLibraryFoldersByProject(projectId),
    enabled: projectId > 0,
  });

  // Single bulk query — replaces the previous N+1 useQueries pattern
  const { data: allProjectFiles, isLoading: projectFilesLoading } = useQuery({
    queryKey: projectKeys.files(projectId),
    queryFn: () => api.getAllLibraryFiles(null, false, projectId),
    enabled: projectId > 0,
  });

  // Group files by folder_id for the section-based render
  const filesByFolder = useMemo(() => {
    const map = new Map<number, LibraryFileListItem[]>();
    for (const file of allProjectFiles ?? []) {
      if (file.folder_id != null) {
        const arr = map.get(file.folder_id) ?? [];
        arr.push(file);
        map.set(file.folder_id, arr);
      }
    }
    return map;
  }, [allProjectFiles]);

  // Per-file print status (#1897); a file absent from the response has 0 of
  // everything. Queue changes made on other pages send no websocket event, so
  // while anything is queued or printing the page polls (visible tab only).
  const { data: fileProgress } = useQuery({
    queryKey: projectKeys.fileProgress(projectId),
    queryFn: () => api.getProjectFileProgress(projectId),
    enabled: projectId > 0,
    refetchInterval: (query) => (hasActivePrints(query.state.data) ? 30_000 : false),
    refetchIntervalInBackground: false,
  });

  const progressByFileId = useMemo(() => {
    const map = new Map<number, FileCounts>();
    for (const row of fileProgress ?? []) map.set(row.file_id, toFileCounts(row));
    return map;
  }, [fileProgress]);

  return { linkedFolders, allProjectFiles, projectFilesLoading, filesByFolder, progressByFileId };
}
