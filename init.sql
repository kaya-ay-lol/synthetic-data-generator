begin;
set local lock_timeout='5s';
create schema demo;
create schema source;
create schema synthetic;
create schema service;
create table demo.drivers (
    id serial primary key,
    full_name varchar(100) not null,
    age int not null check(age between 18 and 80),
    experience int not null check(experience between 0 and age-18),
    rating numeric(3,2) not null check(rating between 1 and 5),
    car_class varchar(20) not null check(car_class in ('Эконом', 'Комфорт', 'Бизнес')),
    registration_date date not null
);

create table demo.passengers (
    id serial primary key,
    full_name varchar(100) not null,
    age int not null check(age between 18 and 100),
    gender varchar(10) not null check(gender in ('Мужской', 'Женский')),
    rating numeric(3,2) not null check(rating between 1 and 5),
    registration_date date not null
);

create table demo.trips (
    id serial primary key,
    driver_id int not null,
    passenger_id int not null,
    distance numeric(6,2) not null check(distance>0),
    duration int not null check(duration>0),
    price numeric(10,2) not null check(price>0),
    traffic_level int not null check(traffic_level between 1 and 10),
    payment_method varchar(20) not null check(payment_method in ('Наличные', 'Карта')),
    trip_date timestamp not null,
    foreign key (driver_id) references demo.drivers(id),
    foreign key (passenger_id) references demo.passengers(id)
);

create table service.experiments (
    id serial primary key,
    source_database text not null,
    source_schema text not null,
    generation_method varchar(50) not null,
    generation_time numeric(12,3) not null check(generation_time>=0),
    created_at timestamp not null default current_timestamp,
    generation_seed bigint,
    generation_settings jsonb
);

create table service.experiment_tables (
    id serial primary key,
    experiment_id int not null,
    table_name text not null,
    original_count bigint not null check(original_count>=0),
    generated_count bigint not null check(generated_count>=0),
    source_oid bigint,
    synthetic_oid bigint,
    foreign key (experiment_id) references service.experiments(id),
    unique(experiment_id, table_name)
);

create table service.quality_results (
    id serial primary key,
    experiment_table_id int not null,
    column_name text not null,
    second_column text,
    metric_name text not null,
    original_value numeric,
    generated_value numeric,
    foreign key (experiment_table_id) references service.experiment_tables(id)
);

create table service.test_queries (
    id serial primary key,
    query_name varchar(100) not null,
    query_text text not null
);

create table service.performance_results (
    id serial primary key,
    experiment_id int not null,
    query_id int not null,
    original_time numeric(12,3) not null check(original_time>=0),
    generated_time numeric(12,3) not null check(generated_time>=0),
    repetitions integer,
    measured_at timestamp,
    foreign key (experiment_id) references service.experiments(id),
    foreign key (query_id) references service.test_queries(id),
    unique(experiment_id, query_id)
);

create or replace function service.get_table_structure(p_table text)
returns table(col text, dtype text, nullable boolean, pk boolean, fk boolean, kind text)
language sql stable as $$
select a.attname::text, format_type(a.atttypid,a.atttypmod), not a.attnotnull,
       exists(select from pg_constraint c where c.conrelid=a.attrelid and c.contype='p' and a.attnum=any(c.conkey)),
       exists(select from pg_constraint c where c.conrelid=a.attrelid and c.contype='f' and a.attnum=any(c.conkey)),
       case when t.typname in ('int2','int4','int8','numeric','float4','float8') then 'number'
            when t.typname in ('varchar','bpchar','text','bool') then 'category' end
from pg_attribute a join pg_type t on t.oid=a.atttypid
where a.attrelid=to_regclass(format('source.%I',p_table)) and a.attnum>0 and not a.attisdropped
order by a.attnum
$$;

create or replace function service.get_column_statistics(s text,t text,c text)
returns table(n bigint,missing_count bigint,lo numeric,hi numeric,avg_val numeric,
              median_val numeric,sd numeric,variance_val numeric)
language plpgsql stable as $$
begin
 if s not in ('source','synthetic') then raise exception 'Недопустимая схема'; end if;
 return query execute format('select count(%1$I),count(*)-count(%1$I),min(%1$I)::numeric,
 max(%1$I)::numeric,avg(%1$I)::numeric,(percentile_disc(0.5) within group(order by %1$I)::numeric
 + percentile_disc(0.5) within group(order by %1$I desc)::numeric)*0.5,
 stddev_samp(%1$I)::numeric,var_samp(%1$I)::numeric from %2$I.%3$I',c,s,t);
end;
$$;

create or replace function service.get_histogram(t text,c text,lo numeric,hi numeric,bins int)
returns table(x1 float8,x2 float8,n bigint)
language plpgsql stable as $$
begin
 if bins not between 1 and 1000 or lo>=hi then raise exception 'Проверьте границы'; end if;
 return query execute format('with counts as (
 select least(width_bucket(%1$I::numeric,$1,$2,$3),$3) k,count(*) n
 from source.%2$I where %1$I is not null group by 1)
 select ($1+($2-$1)*(i-1)/$3)::float8,($1+($2-$1)*i/$3)::float8,coalesce(counts.n,0)
 from generate_series(1,$3) i left join counts on k=i order by i',c,t) using lo,hi,bins;
end;
$$;

create or replace function service.get_category_distribution(t text,c text,p int,sz int)
returns table(label text,n bigint,pct float8,kinds bigint,filled bigint)
language plpgsql stable as $$
begin
 return query execute format('with g as (select %1$I v,count(*) n from source.%2$I
 where %1$I is not null group by 1)
 select v::text,n,100.0::float8*n/sum(n) over ()::float8,count(*) over (),
 (sum(n) over ())::bigint from g order by n desc,v limit $1 offset $2',c,t) using sz,(p-1)*sz;
end;
$$;

create or replace function service.get_correlations(s text,t text,cols text[])
returns table(col_a text,col_b text,r float8)
language plpgsql stable as $$
declare expr text; offsets numeric[]; vals float8[]; i int; j int; k int:=0;
begin
 if s not in ('source','synthetic') or cardinality(cols)>40 then raise exception 'Проверьте параметры'; end if;
 if coalesce(cardinality(cols),0)=0 then return; end if;
 select string_agg(format('min(%I)::numeric',v),',' order by idx) into expr
 from unnest(cols) with ordinality u(v,idx);
 execute format('select array[%s] from %I.%I',expr,s,t) into offsets;
 select string_agg(format('case
 when min(%1$I) filter(where %2$I is not null) < max(%1$I) filter(where %2$I is not null)
 and min(%2$I) filter(where %1$I is not null) < max(%2$I) filter(where %1$I is not null)
 then corr((%1$I::numeric-$1[%3$s])::float8,(%2$I::numeric-$1[%4$s])::float8)
 end',a.v,b.v,a.idx,b.idx),',' order by a.idx,b.idx) into expr
 from unnest(cols) with ordinality a(v,idx) join unnest(cols) with ordinality b(v,idx) on a.idx<=b.idx;
 execute format('select array[%s] from %I.%I',expr,s,t) into vals using offsets;
 for i in 1..cardinality(cols) loop
  for j in i..cardinality(cols) loop
   k:=k+1; col_a:=cols[i]; col_b:=cols[j]; r:=vals[k]; return next;
  end loop;
 end loop;
end;
$$;

create or replace procedure service.calculate_quality(tid int,cols text[])
language plpgsql as $$
declare t text; c text;
begin
 select table_name into strict t from service.experiment_tables
 where id=tid and experiment_id=(select max(id) from service.experiments)
 and source_oid=to_regclass(format('source.%I',table_name))::oid::bigint
 and synthetic_oid=to_regclass(format('synthetic.%I',table_name))::oid::bigint for update;
 if exists(select from service.quality_results where experiment_table_id=tid) then
  raise exception 'Показатели уже сохранены';
 end if;
 foreach c in array cols loop
  insert into service.quality_results(experiment_table_id,column_name,metric_name,original_value,generated_value)
  select tid,c,m.metric,m.x,m.y
  from service.get_column_statistics('source',t,c) a
  cross join service.get_column_statistics('synthetic',t,c) b
  cross join lateral (values ('mean',a.avg_val,b.avg_val),('median',a.median_val,b.median_val),
    ('stddev',a.sd,b.sd),('variance',a.variance_val,b.variance_val),('min',a.lo,b.lo),
    ('max',a.hi,b.hi),('missing_count',a.missing_count,b.missing_count)) m(metric,x,y);
 end loop;
 if cardinality(cols)>1 then
  insert into service.quality_results(experiment_table_id,column_name,second_column,metric_name,original_value,generated_value)
  select tid,a.col_a,a.col_b,'correlation',a.r,b.r
  from service.get_correlations('source',t,cols) a
  join service.get_correlations('synthetic',t,cols) b using(col_a,col_b)
  where a.col_a<>a.col_b order by a.col_a,a.col_b;
 end if;
end;
$$;

create or replace function service.query_catalog(e int)
returns table(grp text,title text,template text)
language plpgsql stable set search_path=pg_catalog as $$
declare t text; c record; tbl text; field text; names text[];
begin
 select array_agg(table_name order by table_name) into names from service.experiment_tables where experiment_id=e;
 if names is null then return; end if;
 if array['drivers','trips','passengers'] <@ names and not exists (
 select from (values ('drivers','id','int'),('drivers','car_class','any'),('drivers','full_name','any'),
 ('passengers','id','int'),('passengers','full_name','any'),('trips','driver_id','int'),
 ('trips','passenger_id','int'),('trips','price','number'),('trips','distance','any'),
 ('trips','payment_method','any'),('trips','id','any')) v(tab,colname,typ)
 where not exists(select from service.get_table_structure(v.tab) a where a.col=v.colname
 and (v.typ='any' or a.kind=v.typ or (v.typ='int' and a.dtype in ('integer','bigint','smallint'))))) then
  return query values
  ('Такси','Количество поездок',$q$select count(*) from {schema}.trips$q$),
  ('Такси','Средняя стоимость поездки',$q$select avg(price) from {schema}.trips$q$),
  ('Такси','Поездки дороже 1000 рублей',$q$select id, distance, price
from {schema}.trips
where price > 1000$q$),
  ('Такси','Распределение способов оплаты',$q$select payment_method, count(*) as total
from {schema}.trips
group by payment_method$q$),
  ('Такси','10 самых дорогих поездок',$q$select id, distance, price
from {schema}.trips
order by price desc, id
limit 10$q$),
  ('Такси','Количество поездок каждого водителя',$q$select d.id, d.full_name, count(t.id) as total
from {schema}.drivers d
left join {schema}.trips t on t.driver_id=d.id
group by d.id, d.full_name$q$),
  ('Такси','Выручка по классам автомобилей',$q$select d.car_class, sum(t.price) as revenue
from {schema}.trips t
join {schema}.drivers d on d.id=t.driver_id
group by d.car_class$q$),
  ('Такси','10 самых активных пассажиров',$q$select p.id, p.full_name, count(t.id) as total
from {schema}.passengers p
join {schema}.trips t on t.passenger_id=p.id
group by p.id, p.full_name
order by total desc, p.id
limit 10$q$),
  ('Такси','Пассажиры без поездок',$q$select p.id, p.full_name
from {schema}.passengers p
where not exists (
    select 1 from {schema}.trips t where t.passenger_id=p.id
)$q$),
  ('Такси','Поездки с водителями и пассажирами',$q$select t.id, d.full_name as driver, p.full_name as passenger, t.distance, t.price
from {schema}.trips t
join {schema}.drivers d on t.driver_id=d.id
join {schema}.passengers p on t.passenger_id=p.id$q$);
 end if;
 grp:='Автоматические';
 foreach t in array names loop
  if position('{schema}' in t)>0 then raise exception 'Имя содержит шаблон схемы'; end if;
  tbl:='{schema}."'||replace(t,'"','""')||'"';
  title:=left(t||' · количество строк',100); template:='select count(*) from '||tbl; return next;
  for c in select * from service.get_table_structure(t) where not pk and not fk loop
   if position('{schema}' in c.col)>0 then continue; end if;
   field:='"'||replace(c.col,'"','""')||'"';
   if c.kind='number' then
    title:=left(t||'.'||c.col||' · среднее',100);
    template:=format('select avg(%s) from %s',field,tbl); return next;
   elsif c.kind='category' then
    title:=left(t||'.'||c.col||' · частоты',100);
    template:=format(E'select %s, count(*) as total\nfrom %s\ngroup by %s',field,tbl,field); return next;
   end if;
  end loop;
 end loop;
end;
$$;

create or replace procedure service.run_performance_test(e int,qid int,reps int,overwrite_old boolean default false)
language plpgsql set search_path=pg_catalog as $$
declare tpl text; turn int; s text; plan json; ms numeric; a numeric:=0; b numeric:=0;
begin
 perform pg_advisory_xact_lock(931752);
 if reps is null or reps not between 1 and 30 or e is distinct from (select max(id) from service.experiments)
 or exists(select from service.experiment_tables where experiment_id=e and
 (source_oid is null or synthetic_oid is null or source_oid is distinct from to_regclass(format('source.%I',table_name))::oid::bigint
 or synthetic_oid is distinct from to_regclass(format('synthetic.%I',table_name))::oid::bigint)) then
  raise exception 'Проверьте набор и число повторений';
 end if;
 select c.template into strict tpl from service.query_catalog(e) c
 join service.test_queries q on q.query_name=c.title and q.query_text=c.template where q.id=qid;
 if overwrite_old is not true and exists(select from service.performance_results where experiment_id=e and query_id=qid)
 then raise exception 'Замер уже сохранён'; end if;
 for turn in 0..reps loop
  foreach s in array (case when turn%2=0 then array['source','synthetic'] else array['synthetic','source'] end) loop
   execute 'explain (analyze, format json) '||replace(tpl,'{schema}',s) into plan;
   if turn>0 then
    ms:=(plan->0->>'Execution Time')::numeric;
    if s='source' then a:=a+ms; else b:=b+ms; end if;
   end if;
  end loop;
 end loop;
 insert into service.performance_results(experiment_id,query_id,original_time,generated_time,repetitions,measured_at)
 values(e,qid,round(a/reps,3),round(b/reps,3),reps,clock_timestamp())
 on conflict(experiment_id,query_id) do update set original_time=excluded.original_time,
 generated_time=excluded.generated_time,repetitions=excluded.repetitions,measured_at=excluded.measured_at;
end;
$$;

create or replace view service.generation_comparison as
select e.id as experiment_id, e.generation_method, e.generation_time,
       count(q.original_value-q.generated_value) as correlations_count,
       round(avg(abs(q.original_value-q.generated_value)),4) as mae,
       round(max(abs(q.original_value-q.generated_value)),4) as max_error,
       round(min(abs(q.original_value-q.generated_value)),4) as min_error
from service.experiments e
join service.experiment_tables t on e.id=t.experiment_id
join service.quality_results q on t.id=q.experiment_table_id
where q.metric_name='correlation'
group by e.id, e.generation_method, e.generation_time;

create or replace view service.performance_comparison as
select e.id as experiment_id, e.generation_method, q.query_name,
       p.original_time, p.generated_time,
       round(p.generated_time/nullif(p.original_time,0),3) as coefficient,
       p.repetitions, p.measured_at
from service.performance_results p
join service.experiments e on p.experiment_id=e.id
join service.test_queries q on p.query_id=q.id;

create or replace function service.get_experiment_statistics(p_experiment_id int)
returns table(generation_method varchar, tables_count bigint, total_original numeric,
              total_generated numeric, generation_time numeric, mae numeric)
as $$
begin
    return query
    select e.generation_method, count(t.id), sum(t.original_count), sum(t.generated_count),
           e.generation_time, g.mae
    from service.experiments e
    join service.experiment_tables t on e.id=t.experiment_id
    left join service.generation_comparison g on e.id=g.experiment_id
    where e.id=p_experiment_id
    group by e.id, e.generation_method, e.generation_time, g.mae;
end;
$$ language plpgsql;

create or replace function service.get_table_quality(p_experiment_id int, p_table_name text)
returns table(table_name text, correlations_count bigint, mae numeric, max_error numeric, min_error numeric)
as $$
begin
    return query
    select t.table_name, count(q.original_value-q.generated_value),
           round(avg(abs(q.original_value-q.generated_value)),4),
           round(max(abs(q.original_value-q.generated_value)),4),
           round(min(abs(q.original_value-q.generated_value)),4)
    from service.experiment_tables t
    join service.quality_results q on t.id=q.experiment_table_id
    where t.experiment_id=p_experiment_id and t.table_name=p_table_name
      and q.metric_name='correlation'
    group by t.table_name;
end;
$$ language plpgsql;

create or replace procedure service.delete_experiment(p_experiment_id integer)
language plpgsql as $$
begin
    perform pg_advisory_xact_lock(931752);
    perform 1 from service.experiments where id=p_experiment_id for update;
    if not found then
        raise exception 'Эксперимент не найден';
    end if;
    if p_experiment_id=(select max(id) from service.experiments) then
        raise exception 'Последний эксперимент защищён от удаления';
    end if;
    delete from service.performance_results where experiment_id=p_experiment_id;
    delete from service.quality_results q using service.experiment_tables t
        where q.experiment_table_id=t.id and t.experiment_id=p_experiment_id;
    delete from service.experiment_tables where experiment_id=p_experiment_id;
    delete from service.experiments where id=p_experiment_id;
end;
$$;

create or replace function service.compare_experiments(a int,b int)
returns table(same_size boolean,same_pairs boolean,time_delta numeric,reduction numeric)
language sql stable as $$
with sizes as (
 select table_name,original_count,generated_count from service.experiment_tables
 where experiment_id in (a,b) group by 1,2,3 having count(distinct experiment_id)<>2
), pairs as (
 select t.table_name,least(q.column_name,q.second_column),greatest(q.column_name,q.second_column)
 from service.quality_results q join service.experiment_tables t on t.id=q.experiment_table_id
 where t.experiment_id in (a,b) and q.metric_name='correlation'
 and q.generated_value is not null and q.original_value is not null
 group by 1,2,3 having count(distinct t.experiment_id)<>2 or max(q.original_value)-min(q.original_value)>=0.00000001
)
select not exists(select from sizes),not exists(select from pairs),
 round(100*(y.generation_time-x.generation_time)/nullif(x.generation_time,0),2),
 round(100*abs(g.mae-h.mae)/nullif(greatest(g.mae,h.mae),0),2)
from service.experiments x cross join service.experiments y
left join service.generation_comparison g on g.experiment_id=x.id
left join service.generation_comparison h on h.experiment_id=y.id
where x.id=a and y.id=b
$$;

create or replace function service.compare_performance(a int,b int)
returns table(title text,reps int,ms_a numeric,ms_b numeric,change_pct numeric,
 total_a numeric,total_b numeric,total_pct numeric)
language sql stable as $$
with runs as (
 select p.experiment_id,q.query_name,q.query_text,p.repetitions,p.generated_time,
 count(*) over(partition by p.experiment_id,q.query_name) n
 from service.performance_results p join service.test_queries q on p.query_id=q.id
 where p.experiment_id in (a,b)
), common as (
 select x.query_name::text title,x.repetitions reps,x.generated_time u,y.generated_time v,
 sum(x.generated_time) over () sa,sum(y.generated_time) over () sb
 from runs x join runs y using(query_name,query_text,repetitions)
 where x.experiment_id=a and y.experiment_id=b and x.n=1 and y.n=1
)
select title,reps,u,v,round(100*(v-u)/nullif(u,0),2),sa,sb,round(100*(sb-sa)/nullif(sa,0),2)
from common order by title
$$;

create or replace function service.protect_test_queries()
returns trigger language plpgsql as $$
begin
    if tg_op='UPDATE' then
        if new is not distinct from old then return new; end if;
    end if;
    if exists(select 1 from service.performance_results where query_id=old.id) then
        raise exception 'Запрос уже использован в замерах. Создайте новый запрос.';
    end if;
    if tg_op='DELETE' then return old; end if;
    return new;
end;
$$;

drop trigger if exists trg_protect_test_queries on service.test_queries;
create trigger trg_protect_test_queries
before update or delete on service.test_queries
for each row execute function service.protect_test_queries();


commit;
