select id, generation_method, generation_seed, generation_settings from service.experiments order by id;
select * from service.generation_comparison order by experiment_id;
select * from service.performance_comparison order by experiment_id, query_name;
select e.id, s.* from service.experiments e
cross join lateral service.get_experiment_statistics(e.id) s order by e.id;
select t.experiment_id, q.* from service.experiment_tables t
cross join lateral service.get_table_quality(t.experiment_id,t.table_name) q
order by t.experiment_id,t.table_name;
select count(*) filter(where d.id is null) as missing_drivers,
       count(*) filter(where p.id is null) as missing_passengers
from synthetic.trips t
left join synthetic.drivers d on d.id=t.driver_id
left join synthetic.passengers p on p.id=t.passenger_id;
