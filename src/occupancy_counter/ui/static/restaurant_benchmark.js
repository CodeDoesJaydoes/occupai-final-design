// This daily-visitor benchmark never enters room readings or their forecasts.
let restaurantBenchmarkLoaded = false;
let restaurantBenchmarkLoading = false;

function benchmarkValue(value, digits=1) {
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : 'Unknown';
}

function renderRestaurantBenchmark(data) {
  $('restaurantModelMae').textContent=benchmarkValue(data.comparison.sarimax.mae,2);
  $('restaurantWeeklyMae').textContent=benchmarkValue(data.comparison.same_weekday_last_week.mae,2);
  $('restaurantImprovement').textContent=`${benchmarkValue(data.mae_reduction_vs_weekly_percent,2)}%`;
  $('restaurantComparedDays').textContent=data.common_days;
  $('restaurantBenchmarkMessage').textContent=`${data.observed_days} actual daily counts across ${data.planned_days} dates. Scores compare all three methods on the same ${data.common_days} dates; missing counts stay unknown.`;
  $('restaurantBenchmarkPeriod').textContent=`${data.restaurant_genre} · ${data.restaurant_id} · 4 weekly issues, each forecasting 7 days`;
  const weekends=data.weekend_comparison;
  $('restaurantWeekendWarning').textContent=`Weekend limitation: SARIMAX error ${benchmarkValue(weekends.sarimax.mae,2)} vs prior-week ${benchmarkValue(weekends.same_weekday_last_week.mae,2)} visitors on ${weekends.sarimax.n} shared dates. Results cover one historical restaurant.`;
  $('restaurantLastValueScore').textContent=`Last-value baseline MAE: ${benchmarkValue(data.comparison.last_observed_value.mae,2)} visitors on the same ${data.common_days} dates. MAE measures average absolute error; lower is better.`;
  const holder=$('restaurantBenchmarkRows');holder.replaceChildren();
  for(const point of data.points) {
    const row=document.createElement('tr');
    const error=point.sarimax_error;
    const values=[point.visit_date,benchmarkValue(point.actual,0),benchmarkValue(point.sarimax),
      benchmarkValue(point.same_weekday_last_week,0),benchmarkValue(point.last_observed_value,0),error==null?'Unknown':`${error>0?'+':''}${benchmarkValue(error)}`,point.common?'Included':'Excluded'];
    for(const value of values){const cell=document.createElement('td');cell.textContent=value;row.append(cell);}
    holder.append(row);
  }
  // Japanese calendar dates are plotted at a fixed time; no local date shifting.
  const points=data.points.map(p=>({...p,time:`${p.visit_date}T00:00:00+09:00`}));
  $('restaurantBenchmarkResults').hidden=false;
  drawSeries('restaurantTrend',points,[{key:'actual',color:'var(--ink)'},
    {key:'sarimax',color:'var(--accent)'},{key:'same_weekday_last_week',color:'var(--amber)',dashed:true}]);
  $('restaurantTrend').setAttribute('aria-label',`Actual and predicted visitors per day, ${data.evaluation_start} to ${data.evaluation_end}, Japan dates. ${data.observed_days} observed counts; missing actuals are gaps.`);
}

async function loadRestaurantBenchmark(force=false) {
  if(window.location.hash!=='#analytics'||restaurantBenchmarkLoading||(restaurantBenchmarkLoaded&&!force))return;
  restaurantBenchmarkLoading=true;
  try {
    const data=await api('/api/restaurant-benchmark',{signal:AbortSignal.timeout(8000)});
    renderRestaurantBenchmark(data);restaurantBenchmarkLoaded=true;
  } catch(error) {
    restaurantBenchmarkLoaded=false;
    $('restaurantBenchmarkResults').hidden=true;
    $('restaurantBenchmarkMessage').textContent=`Restaurant evaluation unavailable. ${error.message}`;
  } finally {restaurantBenchmarkLoading=false;}
}
window.addEventListener('hashchange',()=>void loadRestaurantBenchmark());
$('refreshAnalytics').addEventListener('click',()=>void loadRestaurantBenchmark(true));
void loadRestaurantBenchmark();
