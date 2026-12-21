import React, {useEffect, useState} from "react";
import {HistoryVersionList} from "./HistoryVersionList";
import {HistoryAbCompareView} from "./HistoryAbCompareView";

/**
 * Shared Studio panel that mounts the read-only history version list and the
 * historical A/B compare view. It owns only the local selection glue: the
 * selected list row seeds compare side A. All persistence stays read-only and
 * served by the existing history APIs; the live Program Monitor is never used
 * as historical image evidence.
 */
export type HistoryStudioPanelProps = {
  projectId: string;
  revision?: string;
};

export const HistoryStudioPanel: React.FC<HistoryStudioPanelProps> = ({projectId, revision}) => {
  const [selectedVersionId, setSelectedVersionId] = useState<string | null>(null);
  useEffect(() => {
    setSelectedVersionId(null);
  }, [projectId]);
  return (
    <section
      id="fs-history-studio-panel"
      className="fs-inspector-section fs-history-panel"
      data-film-history-panel="true"
      data-history-project-id={projectId}
      data-history-live-revision={revision || ""}
      aria-label="项目历史与 A/B 比较"
    >
      <h4>项目历史</h4>
      <p className="fs-inspector-description">
        只读列出已保存历史版本，并比较两份历史快照的同一时间画面；不会修改当前 FilmDocument 或历史记录。
      </p>
      <HistoryVersionList
        projectId={projectId}
        selectedVersionId={selectedVersionId}
        onSelectVersion={(versionId) => setSelectedVersionId(versionId)}
      />
      <HistoryAbCompareView
        key={projectId}
        projectId={projectId}
        initialVersionA={selectedVersionId}
      />
    </section>
  );
};

export default HistoryStudioPanel;
