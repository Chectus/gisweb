/* 
  Файл: map_logic.js
  Описание: Ядро клиентской логики интерактивной карты. 
  Обеспечивает инициализацию картографического движка (Leaflet), асинхронную загрузку 
  и кластеризацию векторных слоев по API, обработку BBOX-запросов, генерацию PDF-отчетов 
  и клиентский рендеринг загружаемых пользователем файлов (GeoJSON/KML/SHP).
*/

const nextgisBaseUrl = "";

// Инициализация экземпляра карты с отключенным стандартным контроллером масштаба
const map = L.map("map", { zoomControl: false, minZoom: 3, maxZoom: 18 }).setView([52.03, 117.5], 6);

// Регистрация контроллеров масштаба и зума в пользовательских позициях
L.control.zoom({ position: "bottomleft" }).addTo(map);
L.control.scale({ position: 'bottomright', metric: true, imperial: false }).addTo(map);

// Конфигурация растровых тайловых подложек (Basemaps)
const basemaps = {
    gis2: L.tileLayer("https://tile{s}.maps.2gis.com/tiles?x={x}&y={y}&z={z}&v=1", { subdomains: ["0", "1", "2", "3"], attribution: "&copy; 2GIS", noWrap: true, maxZoom: 19, zIndex: 1 }).addTo(map),
    esri: L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", { attribution: "&copy; Esri", maxZoom: 19, noWrap: true, zIndex: 1 }),
};

// Делегирование событий переключения базовых слоев
document.querySelectorAll('input[name="basemap"]').forEach((radio) => {
    radio.addEventListener("change", (e) => {
        // Сначала удаляем все текущие подложки с карты
        Object.values(basemaps).forEach((layer) => map.removeLayer(layer));
        
        // Если выбрано что-то кроме "none", добавляем нужный слой
        if (e.target.value !== "none") {
            map.addLayer(basemaps[e.target.value]);
        }
    });
});


// Контроллеры состояния боковой навигационной панели
const sidebar = document.getElementById("layersSidebar");
const btnCollapse = document.getElementById("layersSidebarCollapse");
const iconToggle = document.getElementById("layerToggleIcon");

// Адаптивное сворачивание панели для мобильных разрешений экрана
if (window.innerWidth <= 768) {
    if (sidebar) sidebar.classList.add("collapsed");
    if (iconToggle) iconToggle.className = "bi bi-chevron-right";
}

if (btnCollapse) {
    btnCollapse.addEventListener("click", () => {
        sidebar.classList.toggle("collapsed");
        iconToggle.className = sidebar.classList.contains("collapsed") ? "bi bi-chevron-right" : "bi bi-chevron-left";
        setTimeout(() => map.invalidateSize(), 300);
    });
}

map.on('click', () => {
    if (window.innerWidth <= 768 && sidebar && !sidebar.classList.contains("collapsed")) {
        sidebar.classList.add("collapsed");
        if (iconToggle) iconToggle.className = "bi bi-chevron-right";
    }
});

// Валидация состояния родительской директории для каскадного отключения слоев
function isFolderChecked(chk) {
    const folder = chk.closest('.collapse');
    if (!folder) return true;
    const container = folder.parentElement;
    const masterCheck = container.querySelector('.folder-master-checkbox');
    return masterCheck ? masterCheck.checked : true;
}


let dynamicQueryQueue = [];

// Вывод системных уведомлений при отказе в доступе к слою (HTTP 403)
function showForbiddenToast(layerName) {
    let toastContainer = document.getElementById('geo-toast-container');
    if (!toastContainer) {
        toastContainer = document.createElement('div');
        toastContainer.id = 'geo-toast-container';
        toastContainer.className = 'toast-container position-fixed bottom-0 end-0 p-3';
        toastContainer.style.zIndex = '9999';
        document.body.appendChild(toastContainer);
    }
    
    const toastHtml = `
        <div class="toast align-items-center text-bg-danger border-0 show" role="alert" aria-live="assertive" aria-atomic="true">
            <div class="d-flex">
                <div class="toast-body fw-medium">
                    <i class="bi bi-shield-lock-fill me-2"></i> Нет доступа к дата-руму:<br><small>${layerName}</small>
                </div>
                <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast" aria-label="Close" onclick="this.closest('.toast').remove()"></button>
            </div>
        </div>`;
    toastContainer.insertAdjacentHTML('beforeend', toastHtml);
    setTimeout(() => { if (toastContainer.lastChild) toastContainer.lastChild.remove(); }, 4000);
}

// Асинхронное формирование структуры слоев (с поддержкой бесконечной вложенности)
async function initDynamicLayers() {
    try {
        const response = await fetch('/api/layers_config');
        if (!response.ok) throw new Error('Ошибка загрузки конфига');
        const config = await response.json();
        
        const container = document.getElementById('layersAccordion');
        if (!container) return;
        container.innerHTML = ''; 

        let folderIndex = 0;
        let chkIndex = 0;

        // Рекурсивный сборщик HTML-меню
        function buildHtml(node, level, isRoot) {
            let html = '';
            for (const [name, value] of Object.entries(node)) {
                if (Array.isArray(value)) {
                    // Это конечный слой: [vectorId, rasterId, zIndex, isCluster]
                    const vectorId = value[0];
                    const rasterId = value[1] || value[0];
                    
                    // Читаем z-index из JSON (дефолт: 10)
                    const layerZIndex = value[2] !== undefined ? value[2] : 10;
                    // Читаем кластеризацию из JSON
                    const forceCluster = value[3] === true; 
                    
                    const chkId = `chk_${rasterId}_${++chkIndex}`;

                    // --- Валидация прав доступа (RBAC) ---
                    let allowed = [];
                    let isAllAllowed = false;
                    if (typeof userAllowedLayers !== 'undefined') {
                        if (userAllowedLayers === "*") isAllAllowed = true;
                        else if (Array.isArray(userAllowedLayers)) {
                            if (userAllowedLayers.includes("*")) isAllAllowed = true;
                            else allowed = userAllowedLayers;
                        } else if (typeof userAllowedLayers === 'string') {
                            try {
                                const parsed = JSON.parse(userAllowedLayers);
                                if (parsed === "*" || (Array.isArray(parsed) && parsed.includes("*"))) isAllAllowed = true;
                                else if (Array.isArray(parsed)) allowed = parsed;
                            } catch(e) {}
                        }
                    }
                    const isAllowed = isAllAllowed || allowed.includes(rasterId) || allowed.includes(vectorId);

                    if (isAllowed) {
                        // Если в JSON флаг не передан, делаем старую fallback-проверку по имени
                        const isPointLayer = forceCluster || name.includes('Населённые пункты') || name.includes('Месторождения') || name.includes('Рудопроявления') || name.includes('Пункты минерализации');
                        const delta = isPointLayer ? 5000 : 1000;
                        
                        dynamicQueryQueue.push({ chkId: chkId, vectorId: vectorId, delta: delta, name: name });

                        html += `
                        <div class="form-check layer-item d-flex align-items-center">
                            <input class="form-check-input dyn-layer-chk" type="checkbox" id="${chkId}" data-vector="${vectorId}" data-raster="${rasterId}" data-name="${name}" data-hybrid="${isPointLayer}" data-zindex="${layerZIndex}">
                            <label class="form-check-label w-100" for="${chkId}">${name}</label>
                            <button class="btn btn-sm btn-link p-0 ms-auto text-secondary attr-btn" title="Таблица атрибутов" data-vid="${vectorId}" data-lname="${name}">
                                <i class="bi bi-table"></i>
                            </button>
                        </div>`;
                    }
                } else if (typeof value === 'object') {
                    // Это папка (рекурсивный провал внутрь)
                    const subHtml = buildHtml(value, level + 1, false);
                    
                    if (subHtml.trim() !== '') {
                        if (isRoot) {
                            folderIndex++;
                            const currentFolderId = `dyn_folder_${folderIndex}`;
                            html += `
                            <div class="border rounded-3 bg-light p-2 mb-2">
                                <div class="d-flex align-items-center w-100">
                                    <input type="checkbox" class="form-check-input ms-2 me-2 folder-master-checkbox" checked style="cursor: pointer;" title="Включить/скрыть папку">
                                    <button class="btn btn-link btn-sm text-start d-flex justify-content-between align-items-center text-decoration-none fw-bold text-dark ps-2" type="button" data-bs-toggle="collapse" data-bs-target="#${currentFolderId}" style="flex-grow: 1;">
                                        <span><i class="bi bi-folder2-open me-2" style="color: var(--geo-main);"></i>${name}</span>
                                        <i class="bi bi-chevron-down small text-muted toggle-arrow"></i>
                                    </button>
                                </div>
                                <div id="${currentFolderId}" class="accordion-collapse collapse">
                                    <div class="accordion-body p-2 d-flex flex-column gap-1">
                                        ${subHtml}
                                    </div>
                                </div>
                            </div>`;
                        } else {
                            html += `
                            <div class="subfolder-container">
                                <div class="fw-bold mt-2 mb-1 ms-2 small text-secondary d-flex align-items-center">
                                    <input type="checkbox" class="form-check-input me-2 mb-0 sub-master-checkbox" style="margin-top: 0; margin-left: -15px; cursor: pointer;" title="Выбрать подгруппу">
                                    ${name}
                                </div>
                                <div class="ms-3 border-start border-2 border-opacity-25 ps-2 mb-2">
                                    ${subHtml}
                                </div>
                            </div>`;
                        }
                    }
                }
            }
            return html;
        }

        // Запуск сборки с корня конфига
        container.innerHTML = buildHtml(config, 1, true);
        bindDynamicLogic();

    } catch (error) {
        console.error("Сбой сборки меню:", error);
    }
}

// Регистрация слушателей (Адаптировано под бесконечную вложенность)
function bindDynamicLogic() {
    
    document.querySelectorAll('.folder-master-checkbox').forEach(master => {
        master.addEventListener('change', (e) => {
            const folder = e.target.closest('.border').querySelector('.collapse');
            if(folder) {
                folder.querySelectorAll('.dyn-layer-chk').forEach(chk => {
                    chk.dispatchEvent(new Event('folderToggled'));
                });
            }
        });
    });

    // Новый, более надежный обработчик выбора подпапок
    document.querySelectorAll('.sub-master-checkbox').forEach(sub => {
        sub.addEventListener('change', (e) => {
            const isChecked = e.target.checked;
            const container = e.target.closest('.subfolder-container');
            if (container) {
                container.querySelectorAll('.dyn-layer-chk').forEach(chk => {
                    if (chk.checked !== isChecked) {
                        chk.checked = isChecked;
                        chk.dispatchEvent(new Event('change'));
                    }
                });
            }
        });
    });

    document.querySelectorAll('.dyn-layer-chk').forEach(chk => {
        const rasterId = chk.getAttribute('data-raster');
        const vectorId = chk.getAttribute('data-vector');
        const layerName = chk.getAttribute('data-name');
        const isHybrid = chk.getAttribute('data-hybrid') === 'true';
        // Берем z-index из HTML, куда его заботливо положил наш сборщик
        const layerZIndex = parseInt(chk.getAttribute('data-zindex'));
        
        const switchZoom = 9;
        
        const tmsLayer = L.tileLayer(`${nextgisBaseUrl}/api/component/render/tile?resource=${rasterId}&nd=204&z={z}&x={x}&y={y}`, {
            transparent: true, format: 'image/png', noWrap: true, zIndex: layerZIndex
        });

        let clusterGroup = null;
        let isVectorLoaded = false;
        
        if (isHybrid) {
            clusterGroup = L.markerClusterGroup({ maxClusterRadius: 50 });
        }

        async function loadHybridVector() {
            if (isVectorLoaded || !isHybrid) return;
            try {
                const response = await fetch(`${nextgisBaseUrl}/api/resource/${vectorId}/geojson?srs=4326`);
                if (response.status === 403) {
                    showForbiddenToast(layerName);
                    chk.checked = false;
                    return;
                }
                const data = await response.json();
                if (data && data.features) {
                    const geoJsonLayer = L.geoJSON(data, {
                        coordsToLatLng: function (coords) {
                            if (Math.abs(coords[0]) > 180 || Math.abs(coords[1]) > 90) {
                                const pt = L.point(coords[0], coords[1]);
                                return L.CRS.EPSG3857.unproject(pt); 
                            }
                            return new L.LatLng(coords[1], coords[0]);
                        },
                        pointToLayer: function (feature, latlng) {
                            return L.circleMarker(latlng, { radius: 5, fillColor: "#6c757d", color: "#ffffff", weight: 1, opacity: 1, fillOpacity: 0.9 });
                        }
                    });
                    clusterGroup.addLayer(geoJsonLayer);
                }
                isVectorLoaded = true;
            } catch (e) {
                console.error("Ошибка вектора:", e);
            }
        }

        function updateVisibility() {
            if (!(chk.checked && isFolderChecked(chk))) {
                if (map.hasLayer(tmsLayer)) map.removeLayer(tmsLayer);
                if (isHybrid && clusterGroup && map.hasLayer(clusterGroup)) map.removeLayer(clusterGroup);
                return;
            }
            
            if (isHybrid) {
                if (map.getZoom() < switchZoom) {
                    if (map.hasLayer(tmsLayer)) map.removeLayer(tmsLayer);
                    if (!map.hasLayer(clusterGroup)) map.addLayer(clusterGroup);
                    if (!isVectorLoaded) loadHybridVector();
                } else {
                    if (map.hasLayer(clusterGroup)) map.removeLayer(clusterGroup);
                    if (!map.hasLayer(tmsLayer)) map.addLayer(tmsLayer);
                }
            } else {
                if (!map.hasLayer(tmsLayer)) map.addLayer(tmsLayer);
            }
        }

        chk.addEventListener("change", updateVisibility);
        chk.addEventListener("folderToggled", updateVisibility);
        if (isHybrid) map.on('zoomend', updateVisibility);
    });
    
    document.querySelectorAll('.attr-btn').forEach(btn => {
        btn.addEventListener('click', async (e) => {
            e.preventDefault();
            const vid = btn.getAttribute('data-vid');
            const lname = btn.getAttribute('data-lname');
            
            const testResponse = await fetch(`${nextgisBaseUrl}/api/resource/${vid}/feature/?geom=no&limit=1`);
            if (testResponse.status === 403) {
                showForbiddenToast(lname);
                return;
            }
            loadAttributeTable(vid, lname);
        });
    });
}

initDynamicLayers();


// Перехват клика по карте и генерация пространственного BBOX-запроса
map.on('click', async function(e) {
    const point = L.CRS.EPSG3857.project(e.latlng);
    
    let activeLayers = dynamicQueryQueue.filter(layer => {
        const checkbox = document.getElementById(layer.chkId);
        return checkbox && checkbox.checked && isFolderChecked(checkbox);
    });

    if (activeLayers.length === 0) return;

    activeLayers.sort((a, b) => b.delta - a.delta);

    for (const layer of activeLayers) {
        const d = layer.delta; 
        const bbox = `${point.x - d} ${point.y - d}, ${point.x + d} ${point.y - d}, ${point.x + d} ${point.y + d}, ${point.x - d} ${point.y + d}, ${point.x - d} ${point.y - d}`;
        const wktPolygon = `POLYGON((${bbox}))`;
        const url = `${nextgisBaseUrl}/api/resource/${layer.vectorId}/feature/?intersects=${encodeURIComponent(wktPolygon)}&geom=no`;
        
        try {
            const response = await fetch(url);
            if (response.status === 403) {
                showForbiddenToast(layer.name);
                continue;
            }
            
            const data = await response.json();

            // Парсинг атрибутов объекта и формирование HTML-структуры карточки
            if (data && data.length > 0) {
                const featureItem = data[0];
                const props = featureItem.fields;
                
                const objectId = featureItem.id || props.id || props.fid || 1;
                const objectName = props.name || props['Название'] || props.title || props.fclass || `Объект #${objectId}`;

                let popupContent = `<div style="min-width: 230px;">
                                      <h6 class="fw-bold mb-2 border-bottom pb-1" style="color: var(--geo-main);">
                                        <i class="bi bi-info-circle me-1" style="color: var(--geo-accent);"></i> Информация об объекте
                                      </h6>
                                      <table class="table table-sm table-bordered table-striped mb-2" style="font-size: 0.8rem;"><tbody>`;
                
                for (const key in props) {
                    if (props[key] !== null && props[key] !== '') {
                        popupContent += `<tr><td class="text-muted fw-bold w-50">${key}</td><td>${props[key]}</td></tr>`;
                    }
                }
                popupContent += `</tbody></table>`;
                
                popupContent += getPopupButtonsHTML(layer.vectorId, objectId, objectName);
                popupContent += `</div>`;

                L.popup({ maxWidth: 400 }).setLatLng(e.latlng).setContent(popupContent).openOn(map);
                break; 
            }
        } catch(err) {
            console.error(`Ошибка при запросе к слою ${layer.vectorId}:`, err);
        }
    }
});


const attrSidebar = document.getElementById('attributeSidebar');
const closeAttrBtn = document.getElementById('closeAttributeSidebar');
const attrContainer = document.getElementById('attributeTableContainer');

if(closeAttrBtn) {
  closeAttrBtn.addEventListener('click', () => { if(attrSidebar) attrSidebar.classList.remove('open'); });
}

// Загрузка полного реестра атрибутов слоя в боковую панель
async function loadAttributeTable(vectorId, layerName) {
  if(attrSidebar) attrSidebar.classList.add('open');
  if(attrContainer) attrContainer.innerHTML = `<div class="text-center mt-5">
                                                  <div class="spinner-border" style="color: var(--geo-main);" role="status"></div>
                                                  <div class="mt-2 text-muted">Стягиваем данные с сервера...</div>
                                               </div>`;

  try {
    const response = await fetch(`${nextgisBaseUrl}/api/resource/${vectorId}/feature/?geom=no`);
    const data = await response.json();

    if (!data || data.length === 0) {
      if(attrContainer) attrContainer.innerHTML = `<div class="alert alert-warning mt-3">Слой пуст или данных нет.</div>`;
      return;
    }

    const firstProps = data[0].fields;
    const allObjectIds = data.map(item => item.id || (item.fields && item.fields.id) || (item.fields && item.fields.fid));

    let tableHTML = `
      <div class="d-flex justify-content-between align-items-center mb-3">
        <div>
          <h6 class="text-secondary mb-0 fw-bold">${layerName}</h6>
          <small class="text-muted">Всего записей: ${data.length}</small>
        </div>
        <button class="btn btn-sm btn-outline-danger fw-medium" id="btnExportFullTable">
          <i class="bi bi-file-earmark-pdf-fill me-1"></i> Экспорт всей таблицы (PDF)
        </button>
      </div>
      <div class="table-responsive">
        <table class="table table-sm table-bordered table-striped" style="font-size: 0.75rem;">
          <thead class="table-light"><tr>`;
    
    for (const key in firstProps) tableHTML += `<th>${key}</th>`;
    tableHTML += `</tr></thead><tbody>`;

    const limit = Math.min(data.length, 500); 
    for (let i = 0; i < limit; i++) {
      tableHTML += `<tr>`;
      for (const key in firstProps) {
        let val = data[i].fields[key];
        tableHTML += `<td>${(val !== null && val !== undefined) ? val : ''}</td>`;
      }
      tableHTML += `</tr>`;
    }
    tableHTML += `</tbody></table></div>`;
    if (data.length > 500) tableHTML += `<div class="text-muted small mt-2">* В предпросмотре показаны первые 500 записей. PDF сформирует полный отчет.</div>`;
    
    if(attrContainer) {
      attrContainer.innerHTML = tableHTML;
      document.getElementById('btnExportFullTable').addEventListener('click', () => {
        downloadBulkLayerReport(vectorId, allObjectIds, layerName);
      });
    }
  } catch(err) {
    if(attrContainer) attrContainer.innerHTML = `<div class="alert alert-danger mt-3">Ошибка загрузки данных.</div>`;
  }
}

// Контроллер синхронизации пользовательского масштаба
const scaleSelect = document.getElementById('scaleSelect');
if (scaleSelect) {
  scaleSelect.addEventListener('change', (e) => {
    map.setZoom(parseInt(e.target.value));
  });

  map.on('zoomend', () => {
    const currentZoom = map.getZoom();
    let closestOption = scaleSelect.options[0];
    let minDiff = Infinity;
    
    Array.from(scaleSelect.options).forEach(opt => {
      const diff = Math.abs(parseInt(opt.value) - currentZoom);
      if (diff < minDiff) {
        minDiff = diff;
        closestOption = opt;
      }
    });
    scaleSelect.value = closestOption.value;
  });
  map.fire('zoomend');
}


let compareCart = []; 
let currentLayerId = null; 

// Безопасное экранирование кавычек в названиях объектов для передачи в inline onclick
function escapeQuotes(str) {
    return String(str || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '&quot;');
}

// Компоновка интерфейса управления отчетами для карточки объекта
function getPopupButtonsHTML(layerId, objectId, objectName) {
    const safeName = escapeQuotes(objectName);
    return `
        <div class="mt-3 border-top pt-2">
            <button class="btn btn-sm btn-outline-danger w-100 mb-2 fw-medium" 
                    onclick="downloadReport('solo', ${layerId}, ${objectId})">
                <i class="bi bi-file-pdf me-1"></i> Скачать PDF
            </button>
            <button class="btn btn-sm w-100 fw-medium ${isObjectInCart(objectId) ? 'btn-success' : 'btn-outline-primary'}" 
                    onclick="toggleCompareCart(${layerId}, ${objectId}, '${safeName}', this)">
                <i class="bi ${isObjectInCart(objectId) ? 'bi-check-lg' : 'bi-plus-circle'} me-1"></i> 
                ${isObjectInCart(objectId) ? 'В таблице' : 'Добавить в отчет'}
            </button>
        </div>
    `;
}

// Проверка наличия объекта в пуле сравнения
function isObjectInCart(objectId) {
    return compareCart.some(obj => obj.id === objectId);
}

// Валидация и добавление объектов в корзину (с ограничением по слою)
function toggleCompareCart(layerId, objectId, objectName, btnElement) {
    if (currentLayerId !== null && currentLayerId !== layerId && compareCart.length > 0) {
        alert("Для сравнения можно добавлять объекты только из одного слоя!");
        return;
    }

    if (isObjectInCart(objectId)) {
        compareCart = compareCart.filter(obj => obj.id !== objectId);
        btnElement.classList.replace('btn-success', 'btn-outline-primary');
        btnElement.innerHTML = '<i class="bi bi-plus-circle me-1"></i> Добавить в отчет';
    } else {
        currentLayerId = layerId;
        compareCart.push({ id: objectId, name: objectName });
        btnElement.classList.replace('btn-outline-primary', 'btn-success');
        btnElement.innerHTML = '<i class="bi bi-check-lg me-1"></i> В таблице';
    }
    updateCompareUI();
}

// Рендеринг пользовательского интерфейса корзины сравнения
function updateCompareUI() {
    const list = document.getElementById('compareList');
    const badge = document.getElementById('compareBadge');
    const btnGenerate = document.getElementById('btnGenerateCompare');
    const btnClear = document.getElementById('btnClearCompare');

    badge.innerText = compareCart.length;

    if (compareCart.length === 0) {
        currentLayerId = null;
        list.innerHTML = `<li class="list-group-item text-center text-muted py-4">Список пуст</li>`;
        btnGenerate.classList.add('d-none');
        btnClear.classList.add('d-none');
    } else {
        list.innerHTML = '';
        compareCart.forEach(obj => {
            const safeName = escapeQuotes(obj.name);
            list.innerHTML += `
                <li class="list-group-item d-flex justify-content-between align-items-center">
                    <span class="small fw-medium text-truncate" style="max-width: 85%;">${obj.name}</span>
                    <i class="bi bi-x-circle-fill text-danger text-opacity-50" style="cursor: pointer;" onclick="toggleCompareCart(${currentLayerId}, ${obj.id}, '${safeName}', document.createElement('button'))"></i>
                </li>
            `;
        });
        
        if (compareCart.length >= 2) {
            btnGenerate.classList.remove('d-none');
        } else {
            btnGenerate.classList.add('d-none');
        }
        btnClear.classList.remove('d-none');
    }
}

// Сброс контекста сравнения
function clearCompareCart() {
    compareCart = [];
    currentLayerId = null;
    updateCompareUI();
    if (window.map) map.closePopup(); 
}


// Формирование PDF-паспортов и сравнительных отчетов (Blob API)
async function downloadReport(mode, layerId = null, objectId = null) {
    const targetLayerId = mode === 'solo' ? layerId : currentLayerId;
    const targetObjectIds = mode === 'solo' ? [objectId] : compareCart.map(obj => obj.id);

    document.body.style.cursor = 'wait';
    if (mode === 'compare') {
        const btn = document.getElementById('btnGenerateCompare');
        btn.innerHTML = '<span class="spinner-border spinner-border-sm me-2"></span>Формирование...';
        btn.disabled = true;
    }

    try {
        const response = await fetch('/api/report/generate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ 
                layer_id: targetLayerId, 
                object_ids: targetObjectIds 
            })
        });

        if (!response.ok) throw new Error('Ошибка генерации PDF на сервере');

        const blob = await response.blob();
        const downloadUrl = window.URL.createObjectURL(blob);
        const a = document.createElement('a');
        
        a.style.display = 'none';
        a.href = downloadUrl;
        
        const dateStr = new Date().toISOString().slice(0,10);
        a.download = mode === 'solo' ? `Passport_${objectId}_${dateStr}.pdf` : `Comparison_${dateStr}.pdf`;
        
        document.body.appendChild(a);
        a.click();
        
        window.URL.revokeObjectURL(downloadUrl);
        a.remove();

    } catch (error) {
        console.error(error);
        alert('Не удалось сгенерировать PDF. Проверьте соединение с сервером.');
    } finally {
        document.body.style.cursor = 'default';
        if (mode === 'compare') {
            const btn = document.getElementById('btnGenerateCompare');
            btn.innerHTML = '<i class="bi bi-file-earmark-pdf-fill me-2"></i>Сгенерировать PDF-сравнение';
            btn.disabled = false;
        }
    }
}

// Пакетная выгрузка всей атрибутивной таблицы слоя в PDF
async function downloadBulkLayerReport(layerId, objectIds, layerName) {
    const btn = document.getElementById('btnExportFullTable');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span> Генерация PDF...';
    }

    try {
        const response = await fetch('/api/report/generate', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ 
                layer_id: parseInt(layerId), 
                object_ids: objectIds 
            })
        });

        if (!response.ok) throw new Error('Ошибка генерации');

        const blob = await response.blob();
        const downloadUrl = window.URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.style.display = 'none';
        a.href = downloadUrl;
        a.download = `Таблица_${layerName}_${new Date().toISOString().slice(0,10)}.pdf`;
        document.body.appendChild(a);
        a.click();
        window.URL.revokeObjectURL(downloadUrl);
        a.remove();
    } catch (e) {
        alert('Не удалось сформировать отчет по таблице.');
        console.error(e);
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = '<i class="bi bi-file-earmark-pdf-fill me-1"></i> Экспорт всей таблицы (PDF)';
        }
    }
}


const userCustomLayers = {};
let customLayersOrder = []; // Индексный стек для управления физическим порядком (Z-index)
let customLayerIdCounter = 0;

// Клиентский парсинг и рендеринг загружаемых файлов (GeoJSON, KML, SHP)
document.getElementById('localGeoInput').addEventListener('change', function(e) {
    const file = e.target.files[0];
    if (!file) return;

    const ext = file.name.split('.').pop().toLowerCase();
    const reader = new FileReader();

    document.body.style.cursor = 'wait';

    // Обработка ZIP-архивов (Shapefile) через shpjs
    if (ext === 'zip') {
        reader.readAsArrayBuffer(file);
        reader.onload = async function(event) {
            try {
                const geojson = await shp(event.target.result);
                addCustomLayerToMap(L.geoJSON(geojson), file.name);
            } catch (err) {
                alert('Ошибка чтения ZIP-архива. Убедитесь, что внутри лежат файлы .shp, .shx и .dbf.');
            } finally { document.body.style.cursor = 'default'; }
        }
    } 
    // Обработка KML-разметки через leaflet-omnivore
    else if (ext === 'kml') {
        reader.readAsText(file);
        reader.onload = function(event) {
            try {
                const layer = omnivore.kml.parse(event.target.result);
                addCustomLayerToMap(layer, file.name);
            } catch (err) {
                alert('Ошибка чтения KML файла.');
            } finally { document.body.style.cursor = 'default'; }
        }
    } 
    // Обработка нативного формата GeoJSON
    else if (ext === 'geojson' || ext === 'json') {
        reader.readAsText(file);
        reader.onload = function(event) {
            try {
                const geojson = JSON.parse(event.target.result);
                addCustomLayerToMap(L.geoJSON(geojson), file.name);
            } catch(err) {
                alert('Ошибка формата GeoJSON.');
            } finally { document.body.style.cursor = 'default'; }
        }
    } 
    else {
        alert('Формат не поддерживается. Загрузите .zip, .kml или .geojson');
        document.body.style.cursor = 'default';
    }
    
    e.target.value = '';
});

// Инициализация загруженного слоя на карте и добавление в стек Z-индексов
function addCustomLayerToMap(leafletLayer, fileName) {
    const layerId = 'custom_' + customLayerIdCounter++;
    
    leafletLayer.setStyle({
        color: '#1b578c', 
        weight: 2,
        fillColor: '#f59e0b',
        fillOpacity: 0.5
    });
    
    leafletLayer.addTo(map); 
    userCustomLayers[layerId] = leafletLayer;
    customLayersOrder.push(layerId); // Размещение на вершине стека рендеринга

    const container = document.getElementById('localLayersContainer');
    const panelHTML = `
        <div class="card border-0 shadow-sm rounded-3 bg-white p-2" id="panel_${layerId}">
            <div class="d-flex justify-content-between align-items-center mb-2 border-bottom pb-1">
                <!-- Блок с галочкой и названием -->
                <div class="d-flex align-items-center" style="max-width: 65%;">
                    <input class="form-check-input me-2 mt-0" type="checkbox" checked onchange="toggleLocalLayer('${layerId}', this.checked)" title="Показать/скрыть слой" style="cursor: pointer;">
                    <span class="small fw-bold text-truncate" title="${fileName}">${fileName}</span>
                </div>
                
                <div>
                    <!-- Элементы управления Z-index -->
                    <button class="btn btn-sm btn-light py-0 px-1" onclick="moveLayer('${layerId}', 'up')" title="На передний план"><i class="bi bi-arrow-up"></i></button>
                    <button class="btn btn-sm btn-light py-0 px-1" onclick="moveLayer('${layerId}', 'down')" title="На задний план"><i class="bi bi-arrow-down"></i></button>
                    <button class="btn btn-sm btn-outline-danger py-0 px-1 ms-1" onclick="removeLayer('${layerId}')"><i class="bi bi-trash"></i></button>
                </div>
            </div>
            
            <div class="row g-2 align-items-center">
                <div class="col-6">
                    <label class="small text-muted" style="font-size: 0.7rem;">Обводка</label>
                    <input type="color" class="form-control form-control-color w-100 p-1 h-25" value="#1b578c" onchange="updateLayerStyle('${layerId}', 'color', this.value)">
                </div>
                <div class="col-6">
                    <label class="small text-muted" style="font-size: 0.7rem;">Заливка</label>
                    <input type="color" class="form-control form-control-color w-100 p-1 h-25" value="#f59e0b" onchange="updateLayerStyle('${layerId}', 'fillColor', this.value)">
                </div>
                <div class="col-7 mt-1">
                    <label class="small text-muted" style="font-size: 0.7rem;">Прозрачность</label>
                    <input type="range" class="form-range" min="0" max="1" step="0.1" value="0.8" oninput="updateLayerStyle('${layerId}', 'opacity', this.value)">
                </div>
                <div class="col-5 mt-1">
                    <label class="small text-muted" style="font-size: 0.7rem;">Толщина</label>
                    <input type="number" class="form-control form-control-sm" value="2" min="1" max="10" oninput="updateLayerStyle('${layerId}', 'weight', this.value)">
                </div>
            </div>
        </div>
    `;
    container.insertAdjacentHTML('afterbegin', panelHTML);
    if (leafletLayer.getBounds && leafletLayer.getBounds().isValid()) {
        map.fitBounds(leafletLayer.getBounds());
    }
}

// Включение и отключение видимости локального слоя
function toggleLocalLayer(layerId, isVisible) {
    const layer = userCustomLayers[layerId];
    if (!layer) return;
    
    if (isVisible) {
        map.addLayer(layer);
    } else {
        map.removeLayer(layer);
    }
}

// Динамическое применение стилей к полигонам и линиям (LineString)
function updateLayerStyle(layerId, styleProp, value) {
    if (!userCustomLayers[layerId]) return;
    const layer = userCustomLayers[layerId];
    
    const styleObj = {};
    
    if (styleProp === 'opacity') {
        // Установка прозрачности одновременно для заливки и контуров геометрии
        const val = parseFloat(value);
        styleObj['opacity'] = val;
        styleObj['fillOpacity'] = val * 0.6; 
    } else {
        styleObj[styleProp] = styleProp === 'weight' ? parseFloat(value) : value;
    }
    
    if (layer.setStyle) {
        layer.setStyle(styleObj);
    }
}

// Математическое управление порядком наложения слоев на карте
function moveLayer(layerId, direction) {
    const index = customLayersOrder.indexOf(layerId);
    if (index === -1) return;

    if (direction === 'up' && index < customLayersOrder.length - 1) {
        // Инверсия с верхним элементом в стеке
        [customLayersOrder[index], customLayersOrder[index + 1]] = [customLayersOrder[index + 1], customLayersOrder[index]];
    } else if (direction === 'down' && index > 0) {
        // Инверсия с нижним элементом в стеке
        [customLayersOrder[index], customLayersOrder[index - 1]] = [customLayersOrder[index - 1], customLayersOrder[index]];
    }

    // Принудительный последовательный рендеринг геометрий для корректного наложения SVG
    customLayersOrder.forEach(id => {
        if (userCustomLayers[id] && userCustomLayers[id].bringToFront) {
            userCustomLayers[id].bringToFront();
        }
    });
}

// Освобождение ресурсов при удалении слоя
function removeLayer(layerId) {
    if (!userCustomLayers[layerId]) return;
    map.removeLayer(userCustomLayers[layerId]); 
    delete userCustomLayers[layerId]; 
    customLayersOrder = customLayersOrder.filter(id => id !== layerId); // Выгрузка из стека Z-индексов
    document.getElementById('panel_' + layerId).remove(); 
}