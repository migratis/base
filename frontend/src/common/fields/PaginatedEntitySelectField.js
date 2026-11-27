import { useState, useEffect, useMemo, useRef } from "react";
import SelectField from "./SelectField";
import CommonService from "../services/common.service";
import { ITEMS_PER_PAGE as pageSize } from "../../settings";
import { useTranslation } from 'react-i18next';
import { IoAddCircleOutline as AddCircleOutline } from 'react-icons/io5';
import { useNavigate } from "react-router-dom";
import { COLOR_LINK } from "../../settings";

export default function PaginatedEntitySelectField ({
  app,
  entity,
  noAddInvite = false,
  status = null,
  extraParams = {},
  valueField = "id",
  labelField = "name",
  name,
  label,
  isMulti = false,
  help = null,
  placeholder = "",
  isSearchable = false,
  required = false,
  isVisible = true,
  serverError = null,
  // A FIELD does not decide where the caret goes — the FORM does. react-select
  // focuses itself on mount when this is on, so a form carrying several selects
  // had several of them claiming focus; a burst of `setValue` (an external
  // lookup fires one per mapped field) then had them handing focus back and
  // forth through re-renders that never settled, and the tab froze with no
  // console error at all. Prod app 8, on the four selects of its Title form —
  // and `EntityForm` had already been passing `autoFocus={false}` to four of
  // its own, one workaround per caller. A caller that genuinely wants the caret
  // still asks for it.
  autoFocus = false,
  inputClass = "",
  disabled = false,
  dispatch = () => {},
}) {
  const { t } = useTranslation(entity);
  const navigate = useNavigate();
  const [options, setOptions] = useState([]);
  const [hasMore, setHasMore] = useState(true);
  const [loading, setLoading] = useState(true);
  const [currentPage, setCurrentPage] = useState(1);
  const [currentTerm, setCurrentTerm] = useState("");
  // The term the options were last asked for.
  const requestedTerm = useRef("");
  
  // Serialise extraParams so the effect dependency comparison is stable.
  const extraKey = JSON.stringify(extraParams);

  const fetchEntities = async (page, search) => {
    setLoading(true);
    const data = await CommonService.getEntities(app, entity, status, search, page, extraParams);
    const list = data?.items ?? [];
    const count = data?.count ?? 0;
    const newOptions = list.map((item) => ({
      value: item[valueField],
      label: item[labelField],
      raw: item,
    }));
    setHasMore((page - 1) * pageSize < count);

    if (search !== "") setOptions(newOptions)
    else setOptions((prev) => {
      const existingIds = new Set(newOptions.map(o => o.value));
      const preserveSelected = prev.filter(v => !existingIds.has(v.value));
      return [...preserveSelected, ...newOptions];
    });

    setLoading(false);
  };
  
  const debounceSearch = (func, wait) => {
    let timeout = null;
    return function executedFunction(...args) {
      const later = () => {
        timeout = null;
        func(...args);
      };
      if (timeout) clearTimeout(timeout);
      timeout = setTimeout(later, wait);
    };
  };

  const handleInputChange = (term) => {    
    setCurrentPage(1);
    setCurrentTerm(term);   
    fetchEntities(1, term);
  };
  
  // An arrow with a body returned nothing here, so the field had no search at
  // all: typing only filtered the page already loaded.
  const debouncedInputChange = useMemo(
    () => debounceSearch(handleInputChange, 350),
    []// eslint-disable-line react-hooks/exhaustive-deps
  );

  // react-select also reports an empty input when the field blurs or its menu
  // closes: only a new term is searched, the full list coming back once after
  // a search.
  const searchTerm = (term) => {
    if (term === requestedTerm.current) return;
    requestedTerm.current = term;
    debouncedInputChange(term);
  };

  const handleMenuScrollToBottom = () => { 
    if (loading || !hasMore) return; 
    setCurrentPage(currentPage + 1);
    fetchEntities(currentPage + 1, currentTerm);  
  }; 

  useEffect(() => {
    setCurrentPage(1);
    setCurrentTerm("");
    requestedTerm.current = "";
    setOptions([]);
    fetchEntities(1, "");
  }, [extraKey]);// eslint-disable-line react-hooks/exhaustive-deps

  return (
    <>
      <SelectField
        name={name}
        help={help}
        required={required}
        isVisible={isVisible}
        autoFocus={autoFocus}
        dispatch={dispatch}
        serverError={serverError}
        label={label}
        placeholder={placeholder}
        disabled={disabled}
        isSearchable={isSearchable}
        options={options}
        isMulti={isMulti}
        inputClass={inputClass}
        onInputChange={searchTerm}
        onMenuScrollToBottom={handleMenuScrollToBottom}
        menuShouldScrollIntoView={false}
        isLoading={loading}
      />

      { !noAddInvite && !loading && options.length === 0 && currentTerm === "" &&
        <div className="migratis-field">
          {t(`no-${entity}-yet-add-first`)}
          <span className="link action" onClick={() => navigate(`/${app}/${entity}s?add=1`)}>
            <AddCircleOutline color={COLOR_LINK} title={t(`add-${entity}`)} height="30px" width="30px"/>
          </span>
        </div>
      }
    </>
  );
}