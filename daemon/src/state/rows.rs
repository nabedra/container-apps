//! The rows of a [`super::ClusterSnapshot`]: read like a slice, shared like an `Arc`.

use std::borrow::Borrow;
use std::cmp::Ordering;
use std::sync::Arc;

/// Rows in the order of their keys. A clone costs one reference count. A change copies only
/// the list of pointers, and only while another clone is alive, never a row it does not touch.
pub struct Rows<T>(Arc<Vec<Arc<T>>>);

impl<T> Rows<T> {
    /// Two readers of the same version share the list. A refreshed copy can
    /// conservatively report a change even when its rows compare equal.
    pub(crate) fn same_version(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0)
    }

    pub fn len(&self) -> usize {
        self.0.len()
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub fn iter(&self) -> Iter<'_, T> {
        Iter(self.0.iter())
    }

    /// The rows `side` calls equal; `side` orders a row against the wanted key.
    pub fn range(&self, side: impl Fn(&T) -> Ordering) -> Iter<'_, T> {
        let (from, to) = self.bounds(side);
        Iter(self.0[from..to].iter())
    }

    fn bounds(&self, side: impl Fn(&T) -> Ordering) -> (usize, usize) {
        let from = self.0.partition_point(|r| side(r) == Ordering::Less);
        let to = from + self.0[from..].partition_point(|r| side(r) == Ordering::Equal);
        (from, to)
    }
}

impl<T: PartialEq> Rows<T> {
    /// Puts `new` in the place of the rows `side` calls equal. Whether that changed anything.
    pub(super) fn put(
        &mut self,
        side: impl Fn(&T) -> Ordering,
        new: impl IntoIterator<Item = T>,
    ) -> bool {
        let (from, to) = self.bounds(side);
        let new: Vec<Arc<T>> = new.into_iter().map(Arc::new).collect();
        if self.0[from..to] == new[..] {
            return false;
        }
        Arc::make_mut(&mut self.0).splice(from..to, new);
        true
    }
}

impl<K: Ord, V> Rows<(K, V)> {
    /// The value of `key`, for rows that are in the order of `K`.
    pub fn get<Q: Ord + ?Sized>(&self, key: &Q) -> Option<&V>
    where
        K: Borrow<Q>,
    {
        let at = self.0.binary_search_by(|r| r.0.borrow().cmp(key)).ok()?;
        Some(&self.0[at].1)
    }

    pub fn contains_key<Q: Ord + ?Sized>(&self, key: &Q) -> bool
    where
        K: Borrow<Q>,
    {
        self.get(key).is_some()
    }
}

impl<T> Clone for Rows<T> {
    fn clone(&self) -> Self {
        Rows(self.0.clone())
    }
}

impl<T> Default for Rows<T> {
    fn default() -> Self {
        Rows(Arc::default())
    }
}

impl<T: std::fmt::Debug> std::fmt::Debug for Rows<T> {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_list().entries(self).finish()
    }
}

impl<T: PartialEq> PartialEq for Rows<T> {
    fn eq(&self, other: &Self) -> bool {
        self.0 == other.0
    }
}

impl<T> FromIterator<T> for Rows<T> {
    fn from_iter<I: IntoIterator<Item = T>>(rows: I) -> Self {
        Rows(Arc::new(rows.into_iter().map(Arc::new).collect()))
    }
}

impl<T> From<Vec<T>> for Rows<T> {
    fn from(rows: Vec<T>) -> Self {
        rows.into_iter().collect()
    }
}

impl<'a, T> IntoIterator for &'a Rows<T> {
    type Item = &'a T;
    type IntoIter = Iter<'a, T>;
    fn into_iter(self) -> Iter<'a, T> {
        self.iter()
    }
}

impl<T: Clone> IntoIterator for Rows<T> {
    type Item = T;
    type IntoIter = std::vec::IntoIter<T>;
    fn into_iter(self) -> Self::IntoIter {
        self.iter().cloned().collect::<Vec<_>>().into_iter()
    }
}

pub struct Iter<'a, T>(std::slice::Iter<'a, Arc<T>>);

impl<'a, T> Iterator for Iter<'a, T> {
    type Item = &'a T;
    fn next(&mut self) -> Option<&'a T> {
        self.0.next().map(|r| &**r)
    }
    fn size_hint(&self) -> (usize, Option<usize>) {
        self.0.size_hint()
    }
}

impl<T> ExactSizeIterator for Iter<'_, T> {}

impl<T> Clone for Iter<'_, T> {
    fn clone(&self) -> Self {
        Iter(self.0.clone())
    }
}
