import LeftNav from "../../../components/LeftNavigation/leftNav"
import ToolsDetailsComponent from "../../../components/MyData/Tools/toolsDetailsComponent";
import RightRail from "../../../components/RightNavigation/rightRail"
import React, { useState, useEffect } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import useUserAuthCheck from "../../../components/common_components/userAuthCheckComponent";


export default function ToolsComponentPage() {

    // ?agentQc=<datasetId>&review=0|1 comes from the upload flow's "Run QC with
    // the agent": open Quality Control and start the agent QC group.
    const location = useLocation();
    const navigate = useNavigate();
    const [agentQcRequest] = useState(() => {
      const params = new URLSearchParams(location.search);
      const datasetId = params.get('agentQc');
      return datasetId ? { datasetId, review: params.get('review') === '1' } : null;
    });

    const [selectedFilter, setSelectedFilter] = useState(agentQcRequest ? 'quality_control_scanpy' : null);
    const [category, setCategory] = useState(agentQcRequest ? 'quality_control' : null);
    // const [presetQuestions, setPresetQuestions] = useState(null);

    // Drop the query so a page reload doesn't start a second group.
    useEffect(() => {
      if (agentQcRequest) navigate(location.pathname, { replace: true });
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    const handleFilterSelection = (category, filter) => {
      setSelectedFilter(category + "_" + filter);
      setCategory(category);
    };

    useUserAuthCheck();

    return(
        <div className="page-container">
            <div className="left-nav border-r left-nav-background">
                <LeftNav handleFilterSelection={handleFilterSelection}/>
            </div>
            {/* Render the selected filter details in the middle of the page */}
            {selectedFilter && (
              <div className="filter-details-tools main-content">
            <ToolsDetailsComponent filter={selectedFilter} category={category} agentQcRequest={agentQcRequest} />
              </div>
            )}
            {!selectedFilter && (
              <div className="tool-message">
                <p>Please select a <strong>Tool</strong> from left to start.</p>
              </div>
            )}
            <div className="right-rail">
                <RightRail/>
            </div>
        </div>
    )
}
